"""T1049: Plan Tiers v1.4 follow-ups.

1 broadcasts stop at 150% of the monthly broadcast-recipient limit; 2 Starter extras price KES 1,200;
3 Starter Meta message count (admin information only); 4 WhatsApp-number limit; 5 activity-log CSV
export (Business, admin only).

Everything is fictional (fake names and numbers). Meta is faked or replaced by a mock that must NOT
be called when a limit says stop. PLAN_ENFORCEMENT is switched on per test.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from platform_admin.services import audit_export, channels as channel_service
from platform_admin.services import embedded_signup
from platform_admin.services import broadcasts as bc
from platform_admin.services import whatsapp
from platform_admin.services.validation import ServiceError
from saas import plans, usage, whatsapp_numbers
from saas.tenant_context import tenant_transaction
from tests import test_broadcasts as tbc
from tests import test_plan_tiers as tpt
from tests.saas_test_support import TENANT_ONE_ID, TENANT_TWO_ID, _connect, app_backend_test_url
from tests.test_bookings_db import superuser

UTC = timezone.utc
T1, T2 = TENANT_ONE_ID, TENANT_TWO_ID
ENFORCE = {"PLAN_ENFORCEMENT": "1"}


def now_period(tenant=T2) -> str:
    with superuser() as cur:
        cur.execute("select timezone from public.tenant_settings where tenant_id = %s", (tenant,))
        zone = cur.fetchone()[0]
    return usage.period_for(datetime.now(UTC), zone)


# ================================================================================ pure rules
class RuleTests(unittest.TestCase):
    def test_the_broadcast_threshold_reuses_the_single_150_constant(self):
        self.assertEqual(plans.AI_PAUSE_FACTOR, 1.5)
        self.assertEqual(plans.BROADCAST_STOP_PERCENT, plans.AI_PAUSE_PERCENT)
        src = Path(plans.__file__).read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^AI_PAUSE_FACTOR\s*=", src, re.M)), 1)
        self.assertFalse(re.search(r"^BROADCAST_\w*FACTOR\s*=", src, re.M))

    def test_thresholds_for_each_plan(self):
        for code, expected in (("starter", None), ("growth", 3000), ("business", 15000)):
            limit = plans.PLAN_DEFINITIONS[code]["limits"][plans.BROADCAST_RECIPIENTS]
            self.assertEqual(plans.broadcast_stop_threshold(limit), expected, code)
        self.assertIsNone(plans.broadcast_stop_threshold(None))     # unlimited never stops
        self.assertEqual(plans.broadcast_stop_threshold(1), 1)      # floor(1.5)
        self.assertEqual(plans.broadcast_stop_threshold(3), 4)      # floor(4.5)

    def test_starter_extras_price_is_1200_and_the_others_are_unchanged(self):
        self.assertEqual(plans.EXTRA_REPLIES_KES_PER_1000, {"starter": 1200, "growth": 500, "business": 400})
        self.assertEqual(plans.stored_limits("starter")["extra_replies_kes_per_1000"], 1200)
        self.assertEqual(plans.definition_for("starter").extra_replies_price, 1200)
        self.assertEqual(plans.definition_for("growth").extra_replies_price, 500)
        self.assertEqual(plans.definition_for("business").extra_replies_price, 400)

    def test_whatsapp_numbers_is_the_seventh_key_with_the_approved_values(self):
        self.assertEqual(len(plans.LIMIT_KEYS), 7)
        self.assertEqual({c: plans.PLAN_DEFINITIONS[c]["limits"][plans.WHATSAPP_NUMBERS]
                          for c in plans.PLAN_ORDER}, {"starter": 1, "growth": 1, "business": 2})
        for code in plans.PLAN_ORDER:
            plans.validate_limits(plans.stored_limits(code))

    def test_a_stored_row_without_the_key_takes_the_code_default_for_its_plan(self):
        """0072 absent: the six-key row is still valid and the code default fills in."""
        for code in plans.PLAN_ORDER:
            row = plans.stored_limits(code)
            row["limits"].pop(plans.WHATSAPP_NUMBERS)
            plans.validate_limits(row)
            info = plans.definition_for(code, row)
            self.assertEqual(info.limit(plans.WHATSAPP_NUMBERS),
                             plans.PLAN_DEFINITIONS[code]["limits"][plans.WHATSAPP_NUMBERS])
        row = plans.stored_limits("growth")
        row["limits"]["whatsapp_numbers"] = 5            # a stored value wins
        self.assertEqual(plans.definition_for("growth", row).limit(plans.WHATSAPP_NUMBERS), 5)

    def test_unknown_or_missing_required_keys_are_still_rejected(self):
        row = plans.stored_limits("growth")
        row["limits"].pop(plans.SEATS)
        with self.assertRaises(ValueError):
            plans.validate_limits(row)
        row = plans.stored_limits("growth")
        row["limits"]["bogus"] = 1
        with self.assertRaises(ValueError):
            plans.validate_limits(row)

    def test_month_bounds_follow_the_tenant_timezone(self):
        start, end = usage.month_bounds(datetime(2027, 1, 15, 12, tzinfo=UTC), "Africa/Nairobi")
        self.assertEqual((start, end), (datetime(2026, 12, 31, 21, tzinfo=UTC),
                                        datetime(2027, 1, 31, 21, tzinfo=UTC)))
        start, end = usage.month_bounds(datetime(2026, 12, 31, 22, tzinfo=UTC), "Africa/Nairobi")
        self.assertEqual(start, datetime(2026, 12, 31, 21, tzinfo=UTC))   # already January there

    def test_csv_cells_are_neutralised_against_formula_injection(self):
        for raw in ("=SUM(A1)", "+1", "-1", "@cmd", "\tx", "\rx"):
            self.assertEqual(audit_export.safe_cell(raw), "'" + raw)
        for raw in ("plain", "", None, "a=b", "12 Dec"):
            self.assertEqual(audit_export.safe_cell(raw), "" if raw is None else raw)

    def test_export_date_range_defaults_and_limits(self):
        zone = ZoneInfo("Africa/Nairobi")
        today = date(2026, 12, 20)
        self.assertEqual(audit_export.parse_range("", "", zone, today),
                         (date(2026, 9, 21), date(2026, 12, 20)))
        self.assertEqual(audit_export.parse_range("2025-12-20", "2026-12-20", zone, today),
                         (date(2025, 12, 20), date(2026, 12, 20)))
        for bad in (("2025-12-19", "2026-12-20"), ("2026-12-21", "2026-12-20"), ("nope", ""),
                    ("", "2026-13-40")):
            with self.assertRaises(ServiceError, msg=str(bad)):
                audit_export.parse_range(bad[0], bad[1], zone, today)

    def test_the_number_limit_message_says_what_to_do(self):
        self.assertEqual(whatsapp_numbers.refusal_message(1),
                         "Your plan allows 1 WhatsApp number. Ask Samma about Business to add another.")
        self.assertEqual(whatsapp_numbers.refusal_message(2),
                         "Your plan allows 2 WhatsApp numbers. Ask Samma about Business to add another.")


# ============================================================================ 1. broadcast stop
@tpt.only_own_tests
class BroadcastStopTests(tpt.PlanFixtureMixin, tbc.BroadcastDatabaseTests):
    def setUp(self):
        super().setUp()
        self._saved = {}
        with superuser() as cur:
            cur.execute("delete from public.tenant_usage_events where tenant_id = any(%s)", ([T1, T2],))
            cur.execute("delete from public.tenant_usage_extras where tenant_id = any(%s)", ([T1, T2],))
        usage.reset_availability()
        usage.reset_warnings()
        self.addCleanup(self._plan_fixture_cleanup)
        self.addCleanup(self._clean_extras)
        # three eligible recipients for marketing
        self._consent("chebet", "MARKETING", "opted_in")
        self._consent("dan", "MARKETING", "opted_in")
        self.enforce()
        self.set_plan("growth", T2)

    def _clean_extras(self):
        with superuser() as cur:
            cur.execute("delete from public.tenant_usage_extras where tenant_id = %s", (T2,))

    def set_used(self, qty, metric="broadcast_recipients"):
        with superuser() as cur:
            cur.execute("delete from public.tenant_usage_events where tenant_id = %s and metric = %s",
                        (T2, metric))
            if qty:
                cur.execute("insert into public.tenant_usage_events (tenant_id, metric, period, event_key, qty) "
                            "values (%s, %s, %s, %s, %s)", (T2, metric, now_period(), f"seed:{uuid.uuid4()}", qty))

    def _live(self):
        broadcast_id = self._draft()
        self.assertEqual(self._confirm(broadcast_id)["count"], 3)
        return broadcast_id

    def _statuses(self, broadcast_id):
        return sorted((v[0], v[1]) for v in self._recipients(broadcast_id).values())

    def test_one_below_the_threshold_sends_and_at_the_threshold_nothing_is_sent(self):
        self.set_used(2999)                                   # floor(2000 x 1.5) - 1
        broadcast_id = self._live()
        first = self._send()
        self.assertEqual(first.outcome, "sent")
        self.assertEqual(self.calls, 1)
        # that send counted: 3000 used = the threshold
        stopped = self._send()
        self.assertEqual(self.calls, 1, "no Meta send call may be made at the threshold")
        self.assertEqual(stopped.detail, bc.PLAN_LIMIT_SKIP)
        self.assertEqual(self._statuses(broadcast_id), [("sent", None), ("skipped", "plan_limit"),
                                                        ("skipped", "plan_limit")])
        self.assertEqual(self._status(broadcast_id), ("completed", usage.BROADCAST_STOP_MESSAGE))
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(self.calls, 1)

    def test_exactly_at_the_threshold_nothing_is_ever_sent(self):
        broadcast_id = self._live()
        self.set_used(3000)
        self._send()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self._statuses(broadcast_id), [("skipped", "plan_limit")] * 3)

    def test_recipients_already_sent_are_unchanged(self):
        broadcast_id = self._live()
        self.assertEqual(self._send().outcome, "sent")
        before = {k: v for k, v in self._recipients(broadcast_id).items() if v[0] == "sent"}
        self.set_used(3000)
        self._send()
        after = {k: v for k, v in self._recipients(broadcast_id).items() if v[0] == "sent"}
        self.assertEqual(before, after)
        self.assertEqual(len(after), 1)

    def test_business_threshold_is_15000(self):
        self.set_plan("business", T2)
        self.set_used(14999)
        broadcast_id = self._live()
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(self.calls, 1)
        self._send()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self._status(broadcast_id)[0], "completed")

    def test_unlimited_never_stops(self):
        unlimited = plans.PlanInfo("growth", "Growth", plans.definition_for("growth").features,
                                   {**plans.definition_for("growth").limits,
                                    plans.BROADCAST_RECIPIENTS: None})
        broadcast_id = self._live()
        self.set_used(10_000_000)
        with patch.object(plans, "read_plan", return_value=unlimited):
            self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(self.calls, 1)
        self.assertEqual(self._status(broadcast_id)[0], "sending")

    def test_starter_with_limit_zero_behaves_as_before(self):
        self.set_plan("starter", T2)
        self.set_used(5)
        broadcast_id = self._live()
        result = self._send()
        self.assertEqual((result.outcome, result.detail), ("skipped", plans.SKIP_REASON))
        self.assertEqual(self.calls, 0)
        self.assertNotIn(bc.PLAN_LIMIT_SKIP, [v[1] for v in self._recipients(broadcast_id).values()])

    def test_extra_ai_replies_do_not_raise_the_broadcast_limit(self):
        with superuser() as cur:
            cur.execute("insert into public.tenant_usage_extras (tenant_id, metric, period, amount, reason) "
                        "values (%s, 'ai_replies', %s, 50000, 'goodwill')", (T2, now_period()))
        self._live()
        self.set_used(3000)
        self._send()
        self.assertEqual(self.calls, 0)

    def test_a_new_broadcast_is_refused_at_or_over_the_threshold_and_allowed_below(self):
        self.set_used(3000)
        first = self._draft()
        with self.assertRaises(ServiceError) as raised:
            self._confirm(first)
        self.assertIn("Stopped: plan limit reached (150%)", raised.exception.message)
        self.assertEqual(self._status(first)[0], "draft")
        scheduled = DAY = datetime.now(UTC) + timedelta(days=1)
        scheduled = scheduled.replace(hour=7, minute=0, second=0, microsecond=0)   # 10:00 Nairobi
        with self.assertRaises(ServiceError):
            self._confirm(first, scheduled_at=scheduled)
        self.set_used(2999)
        self.assertEqual(self._confirm(first)["status"], "sending")

    def test_enforcement_off_never_stops_anything(self):
        os.environ["PLAN_ENFORCEMENT"] = ""
        self.addCleanup(os.environ.__setitem__, "PLAN_ENFORCEMENT", "1")
        plans.clear_cache()
        self.set_used(10_000_000)
        broadcast_id = self._live()
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(self.calls, 1)
        self.assertNotIn(bc.PLAN_LIMIT_SKIP, [v[1] for v in self._recipients(broadcast_id).values()])

    def test_unreadable_counters_fail_open_with_one_warning_per_process(self):
        self._live()
        self.set_used(3000)
        with patch.object(usage, "_stop_figures", side_effect=RuntimeError("counter down")):
            with self.assertLogs("saas.usage", level="WARNING") as logs:
                self.assertEqual(self._send().outcome, "sent")
                self._send()
        self.assertEqual(self.calls, 2, "broadcasts keep sending when counters cannot be read")
        self.assertEqual(len([r for r in logs.records if "Broadcast stop check" in r.getMessage()]), 1)

    def test_the_stop_is_shown_on_the_detail_page_and_the_usage_card(self):
        broadcast_id = self._live()
        self.set_used(3000)
        self._send()
        page = self.client.get(f"/t/{T2}/broadcasts/{broadcast_id}").get_data(as_text=True)
        self.assertIn("Stopped: plan limit reached (150%)", page)
        self.assertIn("data-broadcast-stopped", page)
        self.assertRegex(page, r"3 messages skipped because of the plan limit")
        settings_page = self.client.get(f"/t/{T2}/settings").get_data(as_text=True)
        self.assertIn('data-usage-broadcast data-state="paused"', settings_page)
        self.assertIn("Promotions are paused", settings_page)
        self.set_used(10)
        ok = self.client.get(f"/t/{T2}/settings").get_data(as_text=True)
        self.assertIn('data-usage-broadcast data-state="ok"', ok)
        self.assertNotIn("Promotions are paused", ok)

    def test_the_starter_price_shows_as_1200_on_the_usage_card(self):
        self.set_plan("starter", T2)
        page = self.client.get(f"/t/{T2}/settings").get_data(as_text=True)
        self.assertIn("KES 1,200 per 1,000", page)
        self.set_plan("growth", T2)
        self.assertIn("KES 500 per 1,000", self.client.get(f"/t/{T2}/settings").get_data(as_text=True))


# ======================================================================= 2. bookings past 150%
@tpt.only_own_tests
class BookingsPast150Tests(tpt.PlanFixtureMixin, tpt.DashboardCase):
    def setUp(self):
        super().setUp()
        self._plan_fixture_setup()
        self.url = app_backend_test_url()
        self.enforce()
        self.set_plan("starter", T1)

    def used(self, qty):
        with superuser() as cur:
            cur.execute("delete from public.tenant_usage_events where tenant_id = %s and metric = 'bookings'", (T1,))
            if qty:
                cur.execute("insert into public.tenant_usage_events (tenant_id, metric, period, event_key, qty) "
                            "values (%s, 'bookings', %s, %s, %s)", (T1, now_period(T1), f"seed:{uuid.uuid4()}", qty))

    def test_the_prompt_shows_at_150_percent_and_not_below(self):
        text = "You have used 150% of your plan's bookings this month. Ask Samma about upgrading."
        for used, shown in ((149, False), (224, False), (225, True), (400, True)):
            self.used(used)
            data = usage.summary(T1, self.url)
            self.assertEqual(data["bookings_upgrade_prompt"], shown, used)
            page = self.client.get(f"/t/{T1}/").get_data(as_text=True) if False else None
            self.assertEqual(any(w["level"] == "upgrade" for w in usage.warnings(data)), shown, used)

    def test_the_prompt_text_is_rendered_on_the_owner_overview(self):
        from flask import render_template_string  # noqa: PLC0415,F401

        self.used(225)
        data = usage.summary(T1, self.url)
        with self.app.test_request_context(f"/t/{T1}/"):
            from flask import g  # noqa: PLC0415
            g.tenant_id = T1
            html = self.app.jinja_env.get_template("tenant/_usage_notices.html").render(
                usage_warnings=usage.warnings(data), usage=data, g=g,
                url_for=lambda *a, **k: "/x")
        self.assertIn("You have used 150% of your plan's bookings this month. Ask Samma about upgrading.", html)
        self.used(100)
        data = usage.summary(T1, self.url)
        self.assertEqual(usage.warnings(data), [])

    def test_bookings_are_still_created_past_150_percent(self):
        from tests.test_bookings_db import MON8, NOW, OWNER, at  # noqa: PLC0415
        from saas import bookings as b  # noqa: PLC0415

        self.used(1000)                                        # far past 150% of Starter's 150
        key = f"key-{uuid.uuid4()}"
        booking = self.call(b.create_booking, self.customer, self.sid, self.s1, at(MON8, 10),
                            "dashboard", key, OWNER, now=NOW)
        self.assertTrue(booking["id"])
        self.assertEqual(booking["status"], "confirmed")


# ======================================================================== 3. Starter Meta count
class MetaCountTests(unittest.TestCase):
    ZONE = "Africa/Nairobi"

    def setUp(self):
        self.url = app_backend_test_url()
        self.addCleanup(self._clean)
        self._saved = None
        plans.clear_cache()
        with superuser() as cur:
            cur.execute("select id from public.conversations where tenant_id = %s limit 1", (T1,))
            row = cur.fetchone()
            self.channel = None
            cur.execute("select id from public.tenant_channels where tenant_id = %s limit 1", (T1,))
            self.channel = cur.fetchone()[0]
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, 'Meta Count Test') "
                        "returning id", (T1, "1555" + str(uuid.uuid4().int)[:8]))
            self.customer = cur.fetchone()[0]
            cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id) values "
                        "(%s, %s, %s) returning id", (T1, self.customer, self.channel))
            self.conversation = cur.fetchone()[0]
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("update public.tenant_settings set timezone = %s where tenant_id = %s", (self.ZONE, T1))
        conn.close()

    def _clean(self):
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("delete from public.messages where conversation_id = %s", (self.conversation,))
            cur.execute("delete from public.conversations where id = %s", (self.conversation,))
            cur.execute("delete from public.customers where id = %s", (self.customer,))
        conn.close()

    def message(self, at, status, *, direction="outbound", sender="assistant", payload=None, imported=None):
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                        "sender_type, message_type, body_text, payload, delivery_status, received_at) "
                        "values (%s, %s, %s, %s, %s, 'text', 'fake', %s::jsonb, %s, %s)",
                        (T1, self.channel, self.conversation, direction, sender,
                         __import__("json").dumps(payload or {}), status, at))
            if imported:
                cur.execute("update public.messages set payload = payload || %s::jsonb "
                            "where conversation_id = %s and received_at = %s",
                            (__import__("json").dumps({"imported_from": imported}), self.conversation, at))
        conn.close()

    def count(self, now):
        with tenant_transaction(T1, self.url) as cursor:
            return usage.meta_message_count(cursor, now, self.ZONE)

    def test_counts_delivered_and_read_api_messages_only(self):
        now = datetime(2027, 3, 15, 9, tzinfo=UTC)
        base = datetime(2027, 3, 10, 9, tzinfo=UTC)
        self.message(base, "delivered")
        self.message(base + timedelta(minutes=1), "read", sender="staff")
        self.message(base + timedelta(minutes=2), "delivered", sender="system",
                     payload={"template": {"name": "booking_confirmation"}})
        self.message(base + timedelta(minutes=3), "sent")                 # not delivered
        self.message(base + timedelta(minutes=4), "failed")
        self.message(base + timedelta(minutes=5), None)                   # never reported
        self.message(base + timedelta(minutes=6), "delivered", sender="customer", direction="inbound")
        self.assertEqual(self.count(now), 3)

    def test_coexistence_app_sent_and_imported_messages_are_excluded(self):
        now = datetime(2027, 3, 15, 9, tzinfo=UTC)
        base = datetime(2027, 3, 10, 9, tzinfo=UTC)
        self.message(base, "delivered")
        self.message(base + timedelta(minutes=1), "delivered", sender="staff",
                     payload={"source": "business_app_echo"})
        self.message(base + timedelta(minutes=2), "read", sender="staff", imported="history")
        self.assertEqual(self.count(now), 1)

    def test_the_month_boundary_follows_the_tenant_timezone(self):
        # Nairobi is UTC+3: 21:00 UTC on 31 Mar is midnight 1 Apr there.
        self.message(datetime(2027, 3, 31, 20, 59, 59, tzinfo=UTC), "delivered")   # 23:59:59 on 31 Mar
        self.message(datetime(2027, 3, 31, 21, 0, 0, tzinfo=UTC), "delivered")     # 00:00:00 on 1 Apr
        self.message(datetime(2027, 4, 30, 20, 59, 59, tzinfo=UTC), "read")        # last second of April
        self.message(datetime(2027, 4, 30, 21, 0, 0, tzinfo=UTC), "delivered")     # May
        self.assertEqual(self.count(datetime(2027, 3, 31, 12, tzinfo=UTC)), 1)
        self.assertEqual(self.count(datetime(2027, 4, 10, 12, tzinfo=UTC)), 2)
        self.assertEqual(self.count(datetime(2027, 5, 10, 12, tzinfo=UTC)), 1)

    def test_only_starter_gets_a_figure_and_the_warning_starts_at_2000(self):
        class Cur:
            def __init__(self, n):
                self.n = n

            def execute(self, *a, **k):
                pass

            def fetchone(self):
                return (self.n,)

        now = datetime(2027, 3, 15, 9, tzinfo=UTC)
        self.assertIsNone(usage.meta_messages_for(Cur(5000), "growth", now, self.ZONE))
        self.assertIsNone(usage.meta_messages_for(Cur(5000), "business", now, self.ZONE))
        for n, over in ((1999, False), (2000, True), (2500, True)):
            figures = usage.meta_messages_for(Cur(n), "starter", now, self.ZONE)
            self.assertEqual((figures["count"], figures["cap"], figures["over"]), (n, 2000, over))

    def test_a_read_failure_shows_unavailable_and_changes_nothing(self):
        class Boom:
            def execute(self, sql, *a, **k):
                if "savepoint" not in sql:
                    raise RuntimeError("down")

        figures = usage.meta_messages_for(Boom(), "starter", datetime.now(UTC), self.ZONE)
        self.assertEqual(figures, {"count": None, "cap": 2000, "over": False})

    def test_the_count_works_with_enforcement_off_and_never_touches_sending(self):
        os.environ.pop("PLAN_ENFORCEMENT", None)
        self.message(datetime.now(UTC), "delivered")
        self.assertGreaterEqual(self.count(datetime.now(UTC)), 1)
        src = Path(usage.__file__).read_text(encoding="utf-8")
        body = src[src.index("# --- T1049: information-only Starter Meta message count"):src.index("def add_extra_replies(")]
        for forbidden in ("send_text", "send_template", "dispatch", "insert into", "update public", "delete from"):
            self.assertNotIn(forbidden, body)


# ========================================================================= 4. WhatsApp numbers
class NumberLimitTests(tpt.PlanFixtureMixin, unittest.TestCase):
    """Tenant two has one seeded ACTIVE channel (fictional)."""

    def setUp(self):
        self._saved = {}
        self.url = app_backend_test_url()
        self.addCleanup(self._plan_fixture_cleanup)
        self.addCleanup(self._remove_extra_channels)
        self.enforce()
        whatsapp_numbers.reset_warnings()
        with superuser() as cur:
            cur.execute("select phone_number_id from public.tenant_channels where tenant_id = %s "
                        "order by created_at limit 1", (T2,))
            self.existing = cur.fetchone()[0]
        self.extra_ids: list[str] = []

    def _remove_extra_channels(self):
        conn = _connect()
        with conn, conn.cursor() as cur:
            for pid in self.extra_ids:
                cur.execute("delete from public.tenant_channels where tenant_id = %s and phone_number_id = %s",
                            (T2, pid))
        conn.close()

    def add_channel(self, status="active") -> str:
        pid = f"t1049-{uuid.uuid4().hex[:10]}"
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("insert into public.tenant_channels (tenant_id, channel_type, phone_number_id, status, is_default) "
                        "values (%s, 'whatsapp', %s, %s, false)", (T2, pid, status))
        conn.close()
        self.extra_ids.append(pid)
        return pid

    def refused(self, phone="t1049-new-number"):
        try:
            whatsapp_numbers.check_can_add(T2, phone, self.url)
        except plans.PlanLimitError as error:
            return error.message
        return None

    def test_starter_and_growth_cannot_add_a_second_active_number(self):
        for code in ("starter", "growth"):
            self.set_plan(code, T2)
            self.assertEqual(self.refused(),
                             "Your plan allows 1 WhatsApp number. Ask Samma about Business to add another.", code)

    def test_business_can_add_a_second_but_not_a_third(self):
        self.set_plan("business", T2)
        self.assertIsNone(self.refused())
        self.add_channel()
        self.assertEqual(self.refused(),
                         "Your plan allows 2 WhatsApp numbers. Ask Samma about Business to add another.")

    def test_reconnecting_a_number_the_tenant_already_has_is_never_blocked(self):
        self.set_plan("growth", T2)
        self.assertIsNone(self.refused(self.existing))

    def test_after_a_downgrade_both_numbers_keep_working_and_adding_is_blocked(self):
        self.set_plan("business", T2)
        second = self.add_channel()
        self.set_plan("growth", T2)
        with superuser() as cur:
            cur.execute("select count(*) from public.tenant_channels where tenant_id = %s and status = 'active'", (T2,))
            self.assertEqual(cur.fetchone()[0], 2)               # nothing was disabled or removed
        self.assertIsNone(self.refused(second))                  # refreshing an existing one
        self.assertIsNone(self.refused(self.existing))
        self.assertIsNotNone(self.refused())                     # adding another is blocked

    def test_only_active_whatsapp_channels_are_counted(self):
        # tenant_channels currently only allows channel_type 'whatsapp', so a non-WhatsApp row cannot
        # be inserted; assert the counting query itself carries both predicates.
        import inspect
        src = inspect.getsource(whatsapp_numbers.used_in)
        self.assertIn("channel_type = 'whatsapp'", src)
        self.assertIn("status = 'active'", src)
        self.add_channel("pending")                              # pending does not count either
        self.set_plan("growth", T2)
        with superuser() as cur:
            cur.execute("select count(*) from public.tenant_channels where tenant_id = %s and "
                        "channel_type = 'whatsapp' and status = 'active'", (T2,))
            expected = cur.fetchone()[0]
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("select set_config('app.tenant_id', %s, true)", (T2,))
            cur.execute("select app.current_tenant_id()")
            if cur.fetchone()[0] is not None:
                self.assertEqual(whatsapp_numbers.used_in(cur), expected)
        conn.close()

    def test_disabled_channels_do_not_count(self):
        self.set_plan("growth", T2)
        with superuser() as cur:
            cur.execute("select count(*) from public.tenant_channels where tenant_id = %s and status = "
                        "'active'", (T2,))
            counted = cur.fetchone()[0]
        self.assertEqual(counted, 1)
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("update public.tenant_channels set status = 'disabled' where tenant_id = %s and "
                        "phone_number_id = %s", (T2, self.existing))
        conn.close()
        self.addCleanup(self._reactivate)
        self.assertIsNone(self.refused())

    def _reactivate(self):
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("update public.tenant_channels set status = 'active' where tenant_id = %s and "
                        "phone_number_id = %s", (T2, self.existing))
        conn.close()

    def test_enforcement_off_never_refuses(self):
        self.set_plan("starter", T2)
        os.environ["PLAN_ENFORCEMENT"] = ""
        self.addCleanup(os.environ.__setitem__, "PLAN_ENFORCEMENT", "1")
        self.assertIsNone(self.refused())

    def test_unreadable_plan_or_channels_fail_open_with_one_warning(self):
        with patch.object(plans, "tenant_plan", side_effect=RuntimeError("down")):
            with self.assertLogs("saas.whatsapp_numbers", level="WARNING") as logs:
                self.assertIsNone(self.refused())
                self.assertIsNone(self.refused())
        self.assertEqual(len(logs.records), 1)

    # ---- both write paths, and "no Meta call when refused"
    def _settings(self):
        return tbc.BroadcastDatabaseTests._settings(MagicMock(), )  # not used: see below

    def test_admin_connect_is_refused_before_anything_is_created(self):
        from platform_admin.config import Settings  # noqa: PLC0415

        settings = Settings(secret_key="k" * 40, cookie_secure=False, app_database_url=self.url,
                            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never")
        tenant = {"id": T2, "slug": "test-bakery"}
        form = {"confirm_slug": "test-bakery", "phone_number_id": "t1049-admin-new",
                "waba_id": "w1", "display_phone_number": "+15550001234"}
        self.set_plan("growth", T2)
        with patch("saas.platform.create_channel", return_value="new-id") as create:
            with self.assertRaises(ServiceError) as raised:
                channel_service.connect_channel(settings, "admin", tenant, form)
            self.assertIn("Your plan allows 1 WhatsApp number", raised.exception.message)
            create.assert_not_called()
            self.set_plan("business", T2)
            self.assertEqual(channel_service.connect_channel(settings, "admin", tenant, form), "new-id")
            create.assert_called_once()
            create.reset_mock()
            self.set_plan("growth", T2)
            same = {**form, "phone_number_id": self.existing}                  # reconnect: allowed
            channel_service.connect_channel(settings, "admin", tenant, same)
            create.assert_called_once()

    def test_embedded_signup_is_refused_before_any_meta_call(self):
        from platform_admin.config import Settings  # noqa: PLC0415

        settings = Settings(secret_key="k" * 40, cookie_secure=False, app_database_url=self.url,
                            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never")
        session = {"id": str(uuid.uuid4()), "phone_number_id": "t1049-signup-new", "waba_id": "w1",
                   "coexistence": False, "status": "claimed"}
        for coexistence in (False, True):
            self.set_plan("growth", T2)
            with patch.object(embedded_signup.meta_graph, "exchange_code") as exchange, \
                    patch.object(embedded_signup.meta_graph, "register_phone") as register, \
                    patch.object(embedded_signup.meta_graph, "subscribe_app") as subscribe:
                with self.assertRaises(ServiceError) as raised:
                    embedded_signup._complete_claimed(settings, T2, "user", {**session, "coexistence": coexistence}, "code")
                self.assertIn("Ask Samma about Business", raised.exception.message)
                exchange.assert_not_called()
                register.assert_not_called()
                subscribe.assert_not_called()

    def test_embedded_signup_for_an_unnamed_number_is_refused_before_any_meta_call(self):
        from platform_admin.config import Settings  # noqa: PLC0415

        settings = Settings(secret_key="k" * 40, cookie_secure=False, app_database_url=self.url,
                            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never")
        self.set_plan("growth", T2)
        session = {"id": str(uuid.uuid4()), "phone_number_id": None, "waba_id": "w1",
                   "coexistence": True, "status": "claimed"}
        with patch.object(embedded_signup.meta_graph, "exchange_code", return_value={"access_token": "t"}) as exchange, \
                patch.object(embedded_signup.meta_graph, "waba_phone_numbers",
                             return_value=[{"id": "109876543210987", "display_phone_number": "+15550002222"}]) as waba, \
                patch.object(embedded_signup.meta_graph, "register_phone") as register, \
                patch.object(embedded_signup.meta_graph, "subscribe_app") as subscribe, \
                patch.object(embedded_signup, "_set"):
            with self.assertRaises(ServiceError):
                embedded_signup._complete_claimed(settings, T2, "user", session, "code")
            exchange.assert_not_called()
            waba.assert_not_called()
            register.assert_not_called()
            subscribe.assert_not_called()

    def test_a_pending_channel_does_not_consume_the_limit(self):
        self.set_plan("business", T2)
        self.add_channel("pending")                              # tracked, so cleanup removes it
        self.assertIsNone(self.refused())                        # 1 active + 1 pending: a 2nd active is fine

    def test_usage_summary_lists_used_and_limit(self):
        for code, limit in (("starter", 1), ("growth", 1), ("business", 2)):
            self.set_plan(code, T2)
            data = usage.summary(T2, self.url)
            row = next(c for c in data["caps"] if c["key"] == plans.WHATSAPP_NUMBERS)
            self.assertEqual((row["label"], row["used"], row["limit"]), ("WhatsApp numbers", 1, limit))


# ============================================================================ 5. CSV export
class CsvExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys  # noqa: PLC0415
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
        self.other = self.case.create_tenant(self.pa.SPECS[1])
        self.base = f"/tenants/{self.tenant}"
        plans.clear_cache()
        self.put_on_plan("business")
        self.rows()

    def put_on_plan(self, code, tenant=None):
        tenant = tenant or self.tenant
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("update public.subscriptions set status = 'cancelled' where tenant_id = %s "
                        "and status in ('trial','active','past_due','suspended')", (tenant,))
            cur.execute("insert into public.subscriptions (tenant_id, plan_id, status, billing_method) values "
                        "(%s, (select id from public.plans where code = %s), 'active', 'manual')", (tenant, code))
        conn.close()
        plans.clear_cache()

    def rows(self):
        now = datetime.now(UTC)
        conn = _connect()
        with conn, conn.cursor() as cur:
            for tenant, action, meta, when in (
                    (self.tenant, "members.invited", {"note": "=HYPERLINK(\"http://x\")"}, now - timedelta(days=1)),
                    (self.tenant, "bot.version_activated", {"note": "+1 plain"}, now - timedelta(days=5)),
                    (self.tenant, "old.thing", {}, now - timedelta(days=200)),
                    (self.other, "members.invited", {"secret_marker": "OTHER-TENANT-ROW"}, now - timedelta(days=1))):
                cur.execute("insert into public.audit_log (tenant_id, actor_type, action, entity_type, metadata, "
                            "created_at) values (%s, 'system', %s, 'thing', %s::jsonb, %s)",
                            (tenant, action, __import__("json").dumps(meta), when))
        conn.close()

    def export(self, data=None, tenant=None):
        return self.case.post(f"/tenants/{tenant or self.tenant}/audit/export", data or {})

    def parse(self, response):
        return list(csv.reader(io.StringIO(response.get_data(as_text=True))))

    def test_business_admin_gets_a_csv_with_the_page_columns_and_timezone(self):
        response = self.export()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.mimetype.startswith("text/csv"))
        self.assertIn("attachment", response.headers["Content-Disposition"])
        table = self.parse(response)
        self.assertEqual(table[0], ["Time (Africa/Nairobi)", "What happened", "Who", "Details"])
        actions = [r[1] for r in table[1:]]
        self.assertIn("Members: invited", actions)                       # the page's readable label
        self.assertIn("Bot: version activated", actions)
        self.assertNotIn("Old: thing", actions)                          # 200 days: outside the default 90
        self.assertTrue(all(re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} EAT$", r[0]) for r in table[1:]))
        self.assertIn("Samma (automatic)", [r[2] for r in table[1:]])

    def test_formula_cells_are_escaped_and_other_tenants_rows_never_appear(self):
        body = self.export().get_data(as_text=True)
        self.assertNotIn("OTHER-TENANT-ROW", body)
        table = list(csv.reader(io.StringIO(body)))
        for row in table:
            for cell in row:
                self.assertFalse(cell.startswith(("=", "+", "-", "@", "\t", "\r")), cell)
        from platform_admin import routes  # noqa: PLC0415
        with patch.object(routes, "audit_action_label", return_value="=EVIL()"):
            evil = list(csv.reader(io.StringIO(self.export().get_data(as_text=True))))
        self.assertIn("'=EVIL()", [r[1] for r in evil[1:]])
        for row in evil:
            for cell in row:
                self.assertFalse(cell.startswith("="), cell)

    def test_range_is_honoured_and_over_12_months_is_refused(self):
        today = datetime.now(UTC).date()
        wide = self.export({"from": str(today - timedelta(days=300)), "to": str(today)})
        self.assertIn("Old: thing", [r[1] for r in self.parse(wide)])
        too_wide = self.export({"from": str(today - timedelta(days=400)), "to": str(today)})
        self.assertEqual(too_wide.status_code, 302)                       # flashed refusal, no file
        self.assertNotIn("text/csv", too_wide.headers.get("Content-Type", ""))

    def test_other_plans_get_available_on_business_and_no_file(self):
        for code in ("starter", "growth"):
            self.put_on_plan(code)
            page = self.case.client.get(f"{self.base}/audit").get_data(as_text=True)
            self.assertIn("Available on Business", page)
            self.assertNotIn("Export CSV", page)
            response = self.export()
            self.assertEqual(response.status_code, 302)
            self.assertNotIn("text/csv", response.headers.get("Content-Type", ""))
        self.put_on_plan("business")
        page = self.case.client.get(f"{self.base}/audit").get_data(as_text=True)
        self.assertIn("Export CSV", page)
        self.assertRegex(page, r'(?s)data-audit-export.*?name="csrf_token"')

    def test_a_cross_tenant_or_unknown_id_is_404(self):
        self.assertEqual(self.export(tenant=str(uuid.uuid4())).status_code, 404)

    def test_csrf_and_login_are_required(self):
        response = self.case.client.post(f"{self.base}/audit/export", data={})
        self.assertIn(response.status_code, (400, 403))
        anon = self.case.app.test_client()
        response = anon.post(f"{self.base}/audit/export", data={"csrf_token": "x"})
        self.assertIn(response.status_code, (302, 400, 401, 403))
        self.assertNotIn("text/csv", response.headers.get("Content-Type", ""))

    def test_the_export_is_audit_logged_with_actor_range_and_row_count(self):
        today = datetime.now(UTC).date()
        response = self.export({"from": str(today - timedelta(days=30)), "to": str(today)})
        rows_exported = len(self.parse(response)) - 1
        with self.case.superuser() as cur:
            cur.execute("select actor_user_id::text, metadata from public.audit_log where tenant_id = %s "
                        "and action = 'audit.csv_exported'", (self.tenant,))
            (actor, meta), = cur.fetchall()
        self.assertEqual(actor, self.pa.PLATFORM_ADMIN_USER_ID)
        self.assertEqual((meta["from"], meta["to"], meta["rows"]),
                         (str(today - timedelta(days=30)), str(today), rows_exported))

    def test_an_audit_failure_means_no_file(self):
        from platform_admin.services import audit  # noqa: PLC0415
        with patch.object(audit, "record", side_effect=RuntimeError("audit down")):
            try:
                response = self.export()
            except RuntimeError:
                return
        self.assertNotEqual(response.status_code, 200)

    def test_tenants_have_no_export_route(self):
        from platform_admin.app import create_app  # noqa: PLC0415

        app = self.case.app
        tenant_rules = [r.rule for r in app.url_map.iter_rules() if r.rule.startswith("/t/")]
        self.assertFalse([r for r in tenant_rules if "audit" in r or "export" in r and "audit" in r], tenant_rules)


# ======================================================================= admin pages (3, 4)
class AdminPagesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys  # noqa: PLC0415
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
        patcher = patch.dict(os.environ, ENFORCE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, code):
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("update public.subscriptions set status = 'cancelled' where tenant_id = %s "
                        "and status in ('trial','active','past_due','suspended')", (self.tenant,))
            cur.execute("insert into public.subscriptions (tenant_id, plan_id, status, billing_method) values "
                        "(%s, (select id from public.plans where code = %s), 'active', 'manual')", (self.tenant, code))
        conn.close()
        plans.clear_cache()

    def messages(self, n):
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute("insert into public.tenant_channels (tenant_id, channel_type, phone_number_id, status, is_default) "
                        "values (%s, 'whatsapp', %s, 'pending', false) returning id", (self.tenant, f"t1049-{uuid.uuid4().hex[:8]}"))
            channel = cur.fetchone()[0]
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, 'Fake Person') returning id",
                        (self.tenant, "1555" + str(uuid.uuid4().int)[:8]))
            customer = cur.fetchone()[0]
            cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id) values (%s, %s, %s) "
                        "returning id", (self.tenant, customer, channel))
            conversation = cur.fetchone()[0]
            cur.execute("insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                        "message_type, body_text, delivery_status, received_at) select %s, %s, %s, 'outbound', "
                        "'assistant', 'text', 'x', 'delivered', now() from generate_series(1, %s)",
                        (self.tenant, channel, conversation, n))
        conn.close()

    def page(self):
        return self.case.client.get(f"{self.base}/subscription").get_data(as_text=True)

    def test_starter_shows_the_meta_count_with_a_warning_at_2000(self):
        self.plan("starter")
        self.messages(1999)
        page = self.page()
        self.assertIn("Meta messages this month: <strong>1,999</strong> of 2,000", page)
        self.assertIn('data-admin-meta-messages data-state="ok"', page)
        self.messages(1)
        page = self.page()
        self.assertIn("Meta messages this month: <strong>2,000</strong> of 2,000", page)
        self.assertIn('data-admin-meta-messages data-state="over"', page)
        self.assertIn("badge bad", page)

    def test_growth_and_business_show_no_meta_count(self):
        self.messages(5)
        for code in ("growth", "business"):
            self.plan(code)
            self.assertNotIn("Meta messages this month", self.page())

    def test_the_admin_page_shows_the_numbers_row_and_the_new_price(self):
        self.plan("starter")
        page = self.page()
        self.assertRegex(page, r"WhatsApp numbers</td><td>\d+</td><td>1</td>")
        self.assertIn("KES 1,200 per 1,000", page)
        self.plan("business")
        self.assertRegex(self.page(), r"WhatsApp numbers</td><td>\d+</td><td>2</td>")

    def test_the_tenants_list_shows_the_count_and_can_filter_to_starter_over_2000(self):
        self.plan("starter")
        self.messages(2000)
        default = self.case.client.get("/tenants").get_data(as_text=True)
        self.assertRegex(default, rf'data-meta-count="{self.tenant}"[^>]*>-')       # not computed by default
        page = self.case.client.get("/tenants?meta=show").get_data(as_text=True)
        self.assertRegex(page, rf'data-meta-count="{self.tenant}"[^>]*>\s*<span class="badge bad">2,000 / 2,000')
        over = self.case.client.get("/tenants?meta=over").get_data(as_text=True)
        self.assertIn(f'data-meta-count="{self.tenant}"', over)
        self.messages(0)
        self.plan("growth")
        none = self.case.client.get("/tenants?meta=over").get_data(as_text=True)
        self.assertNotIn(f'data-meta-count="{self.tenant}"', none)
        shown = self.case.client.get("/tenants?meta=show").get_data(as_text=True)
        self.assertRegex(shown, rf'data-meta-count="{self.tenant}"[^>]*>-')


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
