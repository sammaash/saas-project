"""Plan tiers (T1032): the feature gate, the worker gates, the usage counters, the caps.

Everything is fictional. No message is ever sent: Meta is faked in the sender tests and the
dispatch functions are patched in the route tests. PLAN_ENFORCEMENT is switched on per test with
``patch.dict(os.environ)``; with it off the pages must behave as before (differential tests).
"""

from __future__ import annotations

import os
import re
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from platform_admin import plan_gate
from platform_admin.routes import tenant_dashboard
from platform_admin.services import members as members_service
from platform_admin.services import tenant_config
from saas import bookings as b
from saas import plans, usage
from saas.tenant_admin import tenant_admin
from tests import test_automations as ta
from tests import test_booking_followup_rebook as tfr
from tests import test_booking_staff_alerts as tsa
from tests import test_broadcasts as tbc
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    app_backend_test_url,
)
from tests.test_bookings_dashboard import CSRF, DashboardCase
from tests.test_bookings_db import superuser

UTC = timezone.utc
T1, T2 = TENANT_ONE_ID, TENANT_TWO_ID
U = "6a1d2c3e-1111-4222-8333-444455556666"        # an id that exists nowhere
ENFORCE = {"PLAN_ENFORCEMENT": "1"}


def only_own_tests(cls):
    """Keep a subclass of an existing test case from re-running the parent's tests."""
    for name in dir(cls):
        if name.startswith("test") and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


class PlanFixtureMixin:
    """Put a tenant on a plan by code (committed), restore it afterwards, clear counters."""

    @staticmethod
    def write(sql, params=()):
        with superuser() as cur:
            cur.execute(sql, params)

    @staticmethod
    def rows(sql, params=()):
        with superuser() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def set_plan(self, code: str, tenant: str = T1) -> None:
        with superuser() as cur:
            cur.execute("select id, plan_id from public.subscriptions where tenant_id = %s "
                        "and status in ('trial','active','past_due','suspended')", (tenant,))
            row = cur.fetchone()
            if (tenant, "orig") not in self._saved:
                self._saved[(tenant, "orig")] = row
            cur.execute("update public.subscriptions set plan_id = (select id from public.plans "
                        "where code = %s) where id = %s", (code, row[0]))
        plans.clear_cache()

    def _plan_fixture_setup(self):
        self._saved = {}
        with superuser() as cur:                 # other suites leave counters behind: start clean
            cur.execute("delete from public.tenant_usage_events where tenant_id = any(%s)",
                        ([T1, T2],))
        usage.reset_availability()
        self.addCleanup(self._plan_fixture_cleanup)

    def _plan_fixture_cleanup(self):
        with superuser() as cur:
            for (tenant, _), row in self._saved.items():
                cur.execute("update public.subscriptions set plan_id = %s where id = %s",
                            (row[1], row[0]))
            cur.execute("delete from public.tenant_usage_events where tenant_id = any(%s)",
                        ([T1, T2],))
        plans.clear_cache()
        usage.reset_availability()

    def enforce(self, on: bool = True):
        patcher = patch.dict(os.environ, ENFORCE if on else {"PLAN_ENFORCEMENT": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        plans.clear_cache()

    def add_usage(self, metric: str, qty: int, tenant: str = T1, period: str | None = None):
        period = period or usage.period_for(datetime.now(UTC), "Africa/Nairobi")
        with superuser() as cur:
            cur.execute("insert into public.tenant_usage_events (tenant_id, metric, period, "
                        "event_key, qty) values (%s, %s, %s, %s, %s)",
                        (tenant, metric, period, f"test:{uuid.uuid4()}", qty))


# ===========================================================================================
class DefinitionTests(unittest.TestCase):
    """The owner-approved matrix, literally."""

    def test_limits_match_the_approved_matrix(self):
        d = {c: plans.PLAN_DEFINITIONS[c]["limits"] for c in plans.PLAN_ORDER}
        self.assertEqual([d[c][plans.AI_REPLIES] for c in plans.PLAN_ORDER], [1000, 5000, 15000])
        self.assertEqual([d[c][plans.SEATS] for c in plans.PLAN_ORDER], [2, 5, 15])
        self.assertEqual([d[c][plans.CATALOGUE_PRODUCTS] for c in plans.PLAN_ORDER],
                         [50, 500, None])
        self.assertEqual([d[c][plans.BOOKING_SPECIALISTS] for c in plans.PLAN_ORDER], [3, 5, 15])  # owner change 2026-12-14 (was 2)
        self.assertEqual([d[c][plans.BOOKINGS] for c in plans.PLAN_ORDER], [150, None, None])
        self.assertEqual([d[c][plans.BROADCAST_RECIPIENTS] for c in plans.PLAN_ORDER],
                         [0, 2000, 10000])
        self.assertEqual([plans.PLAN_DEFINITIONS[c]["monthly_price"] for c in plans.PLAN_ORDER],
                         [2900, 9900, 24000])
        self.assertEqual(plans.EXTRA_REPLIES_KES_PER_1000, {"starter": 1200, "growth": 500,
                                                             "business": 400})

    def test_features_match_the_approved_matrix(self):
        starter, growth, business = (plans.definition_for(c) for c in plans.PLAN_ORDER)
        for feature in plans.GATED_FEATURES:
            self.assertFalse(starter.allows(feature), feature)
        for feature in (plans.QUOTATIONS, plans.MESSAGE_TEMPLATES, plans.BROADCASTS,
                        plans.AUTOMATIONS, plans.BOOKING_ADVANCED, plans.BOT_QUALITY):
            self.assertTrue(growth.allows(feature), feature)
            self.assertTrue(business.allows(feature), feature)
        self.assertFalse(growth.allows(plans.BOT_QUALITY_COMPARE))
        self.assertTrue(business.allows(plans.BOT_QUALITY_COMPARE))
        for feature in plans.OPEN_FEATURES:
            for plan in (starter, growth, business):
                self.assertTrue(plan.allows(feature), feature)

    def test_stored_limits_are_versioned_and_validated(self):
        for code in plans.PLAN_ORDER:
            ok = plans.validate_limits(plans.stored_limits(code))
            self.assertEqual(ok["version"], 1)
        bad = [None, {}, {"version": 2, "features": [], "limits": {}},
               {"version": 1, "features": ["nope"], "limits": plans.PLAN_DEFINITIONS["growth"]["limits"]},
               {"version": 1, "features": [], "limits": {plans.SEATS: 5}},
               {"version": 1, "features": [], "limits": {**plans.PLAN_DEFINITIONS["growth"]["limits"],
                                                         plans.SEATS: -1}},
               {"version": 1, "features": [], "limits": {**plans.PLAN_DEFINITIONS["growth"]["limits"],
                                                         plans.SEATS: True}}]
        for value in bad:
            with self.assertRaises(ValueError, msg=value):
                plans.validate_limits(value)

    def test_an_invalid_stored_value_falls_back_to_the_builtin_plan(self):
        info = plans.definition_for("starter", {"version": 99})
        self.assertEqual(info.limit(plans.SEATS), 2)
        self.assertEqual(plans.definition_for("unknown-code").code, "growth")

    def test_enforcement_switch_defaults_off(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLAN_ENFORCEMENT", None)
            self.assertFalse(plans.enforcement_enabled())
            self.assertTrue(plans.plan_allows("any", plans.QUOTATIONS))   # no database touched
            self.assertIsNone(plans.plan_limit("any", plans.SEATS))
        for value in ("1", "true", "ON"):
            with patch.dict(os.environ, {"PLAN_ENFORCEMENT": value}):
                self.assertTrue(plans.enforcement_enabled())
        for value in ("", "0", "off", "no"):
            with patch.dict(os.environ, {"PLAN_ENFORCEMENT": value}):
                self.assertFalse(plans.enforcement_enabled())

    def test_unknown_feature_or_limit_is_a_programming_error(self):
        with self.assertRaises(KeyError):
            plans.plan_allows("t", "nope")
        with self.assertRaises(KeyError):
            plans.plan_limit("t", "nope")

    def test_the_migration_is_additive_only(self):
        text = open("db/migrations/0066_plan_tiers.sql", encoding="utf-8").read()
        sql = re.sub(r"--[^\n]*", "", text).lower()
        for forbidden in ("drop table", "drop column", "truncate", "drop constraint",
                          "drop policy", "drop function", "drop index"):
            self.assertNotIn(forbidden, sql, forbidden)
        self.assertNotRegex(sql, r"\bdelete\s+from\b")
        self.assertNotRegex(sql, r"\bupdate\s+public\.(?!plans)")   # only plan rows by code
        self.assertIn("force row level security", sql)


class UsageUnitTests(unittest.TestCase):
    def test_states_at_80_and_100_percent(self):
        self.assertEqual(usage.state_for(0, 1000), "ok")
        self.assertEqual(usage.state_for(799, 1000), "ok")
        self.assertEqual(usage.state_for(800, 1000), "warn")
        self.assertEqual(usage.state_for(999, 1000), "warn")
        self.assertEqual(usage.state_for(1000, 1000), "full")
        self.assertEqual(usage.state_for(1001, 1000), "over")
        self.assertEqual(usage.state_for(10**9, None), "unlimited")
        self.assertEqual(usage.state_for(0, 0), "off")

    def test_month_boundary_follows_the_tenant_timezone(self):
        # 2027-01-31 20:59:59 UTC is 23:59:59 in Nairobi (January); one second later it is
        # 00:00:00 on 1 February there.
        before = datetime(2027, 1, 31, 20, 59, 59, tzinfo=UTC)
        after = before + timedelta(seconds=1)
        self.assertEqual(usage.period_for(before, "Africa/Nairobi"), "2027-01")
        self.assertEqual(usage.period_for(after, "Africa/Nairobi"), "2027-02")
        # The same instants in UTC are both still January; in Auckland both are February.
        self.assertEqual(usage.period_for(after, "UTC"), "2027-01")
        self.assertEqual(usage.period_for(before, "Pacific/Auckland"), "2027-02")
        self.assertEqual(usage.period_for(after, "Not/AZone"), "2027-01")      # bad zone: UTC

    def test_reset_date_is_the_first_of_next_month_locally(self):
        self.assertEqual(usage.reset_date(datetime(2027, 12, 31, 22, 0, tzinfo=UTC),
                                          "Africa/Nairobi").isoformat(), "2028-02-01")
        self.assertEqual(usage.reset_date(datetime(2027, 3, 15, 9, 0, tzinfo=UTC),
                                          "Africa/Nairobi").isoformat(), "2027-04-01")

    def test_warnings_list_only_metrics_at_or_over_80_percent(self):
        data = {"metrics": [
            {"metric": "ai_replies", "state": "warn", "used": 800, "limit": 1000},
            {"metric": "bookings", "state": "ok", "used": 1, "limit": 150},
            {"metric": "broadcast_recipients", "state": "over", "used": 5, "limit": 0}]}
        got = {w["metric"]: w["level"] for w in usage.warnings(data)}
        self.assertEqual(got, {"ai_replies": "warn", "broadcast_recipients": "limit"})


# ===========================================================================================
GATED_ROUTES = {
    plans.QUOTATIONS: [("GET", "/quotations"), ("GET", f"/quotations/{U}"),
                       ("GET", f"/quotations/{U}/pdf"), ("POST", f"/quotations/{U}/resend")],
    plans.MESSAGE_TEMPLATES: [("GET", "/templates"), ("GET", "/templates/new"),
                              ("POST", "/templates/new"), ("GET", f"/templates/{U}"),
                              ("POST", f"/templates/{U}/submit"),
                              ("POST", f"/templates/{U}/archive")],
    plans.BROADCASTS: [("GET", "/broadcasts"), ("GET", "/broadcasts/new"),
                       ("POST", "/broadcasts/new"), ("GET", f"/broadcasts/{U}"),
                       ("POST", f"/broadcasts/{U}/confirm"), ("POST", f"/broadcasts/{U}/pause")],
    plans.AUTOMATIONS: [("POST", "/automations/quotation_followup/settings"),
                        ("POST", "/automations/restock/clear"),
                        ("POST", f"/automations/subscriptions/{U}/cancel")],
    plans.BOOKING_ADVANCED: [("GET", "/bookings/analytics"),
                             ("POST", f"/bookings/team/{U}/alerts"),
                             ("POST", f"/bookings/team/{U}/verify"),
                             ("POST", "/automations/booking_followup/settings"),
                             ("POST", "/automations/booking_rebook/clear")],
    plans.BOT_QUALITY: [("GET", "/bot-quality"), ("POST", "/bot-quality/evaluate"),
                        ("GET", f"/bot-quality/evaluations/{U}")],
    plans.BOT_QUALITY_COMPARE: [("GET", "/bot-quality/compare")],
}
OPEN_PAGES = ["/insights/response-times", "/inbox", "/enquiries", "/catalogue", "/settings", "/whatsapp",
              "/automations", "/bookings", "/bookings/list", "/bookings/services",
              "/bookings/team", "/bookings/settings", "/insights/feedback"]
OPEN_POSTS = ["/automations/booking_confirmation/settings",
              "/automations/booking_reminder_24h/settings",
              "/automations/booking_reminder_2h/settings", "/bookings/settings",
              "/insights/feedback/prompt"]
MARK = 'data-plan-upgrade="'


class GateCase(PlanFixtureMixin, DashboardCase):
    def setUp(self):
        super().setUp()
        self._plan_fixture_setup()
        self.addCleanup(plans.clear_cache)

    def request(self, method, path):
        url = f"/t/{T1}{path}"
        if method == "GET":
            return self.client.get(url)
        return self.client.post(url, data={"csrf_token": CSRF})

    def upgrade_marker(self, response):
        body = response.get_data(as_text=True)
        match = re.search(MARK + r'([a-z_]+)"', body)
        return match.group(1) if match else None


class RouteMatrixTests(GateCase):
    """Every feature key x every plan, GET and POST."""

    def test_gated_routes_show_the_upgrade_screen_and_open_routes_do_not(self):
        self.enforce()
        for code in plans.PLAN_ORDER:
            self.set_plan(code)
            allowed = plans.definition_for(code)
            for feature, routes in GATED_ROUTES.items():
                for method, path in routes:
                    with self.subTest(plan=code, feature=feature, method=method, path=path):
                        response = self.request(method, path)
                        marker = self.upgrade_marker(response)
                        if allowed.allows(feature):
                            self.assertIsNone(marker, f"{code} may use {feature}")
                            self.assertNotEqual(response.status_code, 500)
                        else:
                            self.assertEqual(marker, feature)
                            self.assertEqual(response.status_code, 200)      # a screen, no error
                            body = response.get_data(as_text=True)
                            self.assertIn("Available on", body)
            for path in OPEN_PAGES:
                with self.subTest(plan=code, open_get=path):
                    response = self.request("GET", path)
                    self.assertEqual(response.status_code, 200, path)
                    self.assertIsNone(self.upgrade_marker(response))
            for path in OPEN_POSTS:
                with self.subTest(plan=code, open_post=path):
                    response = self.request("POST", path)
                    self.assertIsNone(self.upgrade_marker(response))
                    self.assertLess(response.status_code, 500)

    def test_the_upgrade_screen_names_the_cheapest_plan_that_has_the_feature(self):
        self.enforce()
        self.set_plan("starter")
        page = self.request("GET", "/quotations").get_data(as_text=True)
        self.assertIn("Available on Growth", page)
        page = self.request("GET", "/bot-quality/compare").get_data(as_text=True)
        self.assertIn("Available on Business", page)
        self.set_plan("growth")
        page = self.request("GET", "/bot-quality/compare").get_data(as_text=True)
        self.assertIn("Available on Business", page)

    def test_a_starter_tenant_cannot_reach_a_gated_feature_by_a_form_post(self):
        self.enforce()
        self.set_plan("starter")
        before = self.rows("select count(*) from public.broadcasts where tenant_id = %s", (T1,))
        response = self.client.post(f"/t/{T1}/broadcasts/new", data={
            "csrf_token": CSRF, "name": "Sneaky", "template_id": U})
        self.assertEqual(self.upgrade_marker(response), plans.BROADCASTS)
        self.assertEqual(self.rows("select count(*) from public.broadcasts where tenant_id = %s",
                                   (T1,)), before)

    def test_every_tenant_endpoint_is_classified(self):
        """A new tenant route must be added to plan_gate (or to this list) on purpose."""
        endpoints = {r.endpoint for r in self.app.url_map.iter_rules()
                     if r.endpoint.startswith("tenant_dashboard.")}
        gated = set(plan_gate.ENDPOINT_FEATURES) | {
            f"tenant_dashboard.{n}" for n in plan_gate.AUTOMATION_ENDPOINTS}
        self.assertLessEqual(gated, endpoints, "plan_gate names an endpoint that does not exist")
        open_endpoints = endpoints - gated
        self.assertEqual(sorted(open_endpoints), sorted(OPEN_ENDPOINTS),
                         "classify the new route in plan_gate.ENDPOINT_FEATURES or OPEN_ENDPOINTS")


OPEN_ENDPOINTS = [
    "tenant_dashboard." + n for n in (
        "attention_live", "automations", "automations_starter_templates", "bookings_cancel", "bookings_cancel_confirm", "bookings_closure_add",
        "bookings_create", "bookings_detail", "bookings_home", "bookings_list", "bookings_new",
        "bookings_note", "bookings_reschedule", "bookings_reschedule_form",
        "bookings_service_create", "bookings_service_detail", "bookings_service_new",
        "bookings_service_staff", "bookings_service_state", "bookings_service_update",
        "bookings_services", "bookings_settings", "bookings_settings_save",
        "bookings_staff_create", "bookings_staff_detail", "bookings_staff_hours",
        "bookings_staff_new", "bookings_staff_state", "bookings_staff_update", "bookings_status",
        "bookings_team", "bookings_time_off_add", "bookings_time_off_edit",
        "bookings_time_off_remove", "bookings_time_off_remove_confirm",
        "bookings_time_off_save", "catalogue", "catalogue_out_of_stock_settings", "catalogue_product_image", "catalogue_product_whatsapp",
        "conversation_detail", "customer_detail",
        "enquiries", "handovers", "home", "inbox", "inbox_alert_again", "inbox_consent", "inbox_conversation", "inbox_fragment",
        "inbox_mark_handled", "inbox_mark_unread", "inbox_reply", "inbox_set_attention", "inbox_set_mode", "inbox_template",
        "inbox_template_send", "inbox_updates", "insights_feedback", "insights_feedback_prompt",
        "promotions",
        "response_times", "settings", "tenant_home", "whatsapp_catalogue", "whatsapp_catalogue_link", "whatsapp_catalogue_sending", "whatsapp_catalogue_sync", "whatsapp_catalogue_unlink", "whatsapp_catalogue_visibility", "whatsapp_connect",
        "whatsapp_connect_complete", "whatsapp_connect_resume", "whatsapp_connect_start", "whatsapp_sync_retry")
]


class DifferentialTests(GateCase):
    """PLAN_ENFORCEMENT off: a Starter tenant sees exactly what a Growth tenant sees."""

    def snapshot(self):
        out = {}
        for feature, routes in GATED_ROUTES.items():
            for method, path in routes:
                response = self.request(method, path)
                out[(method, path)] = (response.status_code, self.upgrade_marker(response),
                                       response.headers.get("Location"))
        for path in OPEN_PAGES:
            response = self.request("GET", path)
            out[("GET", path)] = (response.status_code, self.upgrade_marker(response),
                                  response.headers.get("Location"))
        return out

    def test_with_enforcement_off_the_plan_changes_nothing(self):
        self.enforce(False)
        self.set_plan("growth")
        growth = self.snapshot()
        self.set_plan("starter")
        starter = self.snapshot()
        self.assertEqual(starter, growth)
        self.assertTrue(all(v[1] is None for v in starter.values()), "no upgrade screen when off")

    def test_with_enforcement_off_nothing_in_the_navigation_is_locked(self):
        self.enforce(False)
        self.set_plan("starter")
        page = self.client.get(f"/t/{T1}/automations").get_data(as_text=True)
        self.assertNotIn("nav-lock", page.replace(".nav-lock", ""))
        self.assertNotIn("Available on Growth", page)

    def test_the_usage_card_and_warnings_are_hidden_while_off_but_counting_continues(self):
        self.enforce(False)
        self.set_plan("starter")
        self.add_usage("ai_replies", 999)
        page = self.client.get(f"/t/{T1}/settings").get_data(as_text=True)
        self.assertNotIn("data-usage-card", page)
        self.assertNotIn("data-usage-notice", self.client.get(f"/t/{T1}/").get_data(as_text=True))
        self.assertTrue(usage.record(T1, usage.AI_REPLIES, "off-1", app_backend_test_url()))


class NavigationTests(GateCase):
    def test_gated_features_stay_visible_with_a_lock_on_starter(self):
        self.set_model("products")                  # a services-only business hides Quotations
        self.enforce()
        self.set_plan("starter")
        page = self.client.get(f"/t/{T1}/automations").get_data(as_text=True)
        for label in ("Quotations", "Run a promotion"):
            self.assertRegex(page, rf"<span>{label}</span>", label)       # not hidden
        for label in ("Message templates", "Automations", "Broadcasts", "Bot Studio"):
            self.assertNotIn(f"<span>{label}</span>", page, label)        # admin-only (T1061)
        self.assertGreaterEqual(page.count('class="nav-lock"'), 2)
        self.assertIn("Available on Growth", page)

    def test_growth_has_no_locks_on_the_main_features(self):
        self.set_model("products")
        self.enforce()
        self.set_plan("growth")
        page = self.client.get(f"/t/{T1}/automations").get_data(as_text=True)
        self.assertNotIn('class="nav-lock"', page)


# ===========================================================================================
class CapTests(PlanFixtureMixin, DashboardCase):
    def setUp(self):
        super().setUp()
        self._plan_fixture_setup()
        self.addCleanup(plans.clear_cache)
        self.url = app_backend_test_url()

    def test_a_new_specialist_over_the_cap_is_refused_and_existing_ones_stay(self):
        self.enforce()
        self.set_plan("starter")                       # 3 specialists; the fixture already has 2
        self.assertEqual(len(self.rows("select id from public.booking_staff where tenant_id = %s",
                                       (T1,))), 2)
        self.assertEqual(self.post("/team/new", display_name="Third Person").status_code, 302)
        before = self.rows("select id from public.booking_staff where tenant_id = %s order by id",
                           (T1,))
        self.assertEqual(len(before), 3)
        response = self.post("/team/new", display_name="Fourth Person")
        self.assertEqual(response.status_code, 409, self.html(response)[:300])   # a form error, no 500
        self.assertIn("upgrade your plan", self.html(response))
        self.assertIn("booking specialists", self.html(response))
        self.assertEqual(self.rows("select id from public.booking_staff where tenant_id = %s "
                                   "order by id", (T1,)), before)
        self.set_plan("growth")                         # 5: the same form now works
        self.assertEqual(self.post("/team/new", display_name="Fourth Person").status_code, 302)

    def test_a_new_product_over_the_cap_is_refused_with_a_clear_message(self):
        self.enforce()
        self.set_plan("starter")
        with superuser() as cur:
            cur.execute("select count(*) from public.products where tenant_id = %s", (T1,))
            existing = cur.fetchone()[0]
        starter = plans.definition_for("starter")
        tight = plans.PlanInfo("starter", "Starter", starter.features,
                               {**starter.limits, plans.CATALOGUE_PRODUCTS: existing})
        with patch.object(plans, "read_plan", return_value=tight):
            with self.assertRaises(plans.PlanLimitError) as raised:
                with tenant_admin(T1, self.url) as admin:
                    admin.create_product("Over The Cap Cake")
        self.assertIn("50", plans.cap_message(starter, plans.CATALOGUE_PRODUCTS, 50))
        self.assertIn("upgrade your plan", raised.exception.message)
        with superuser() as cur:
            cur.execute("select count(*) from public.products where tenant_id = %s", (T1,))
            self.assertEqual(cur.fetchone()[0], existing)           # nothing added, nothing removed
            cur.execute("select count(*) from public.products where name = 'Over The Cap Cake'")
            self.assertEqual(cur.fetchone()[0], 0)

    def test_a_product_under_the_cap_is_still_created(self):
        self.enforce()
        self.set_plan("business")                       # unlimited
        with tenant_admin(T1, self.url) as admin:
            product_id = admin.create_product(f"Plan Test Cake {uuid.uuid4().hex[:8]}")
        self.addCleanup(self.write, "delete from public.products where id = %s", (product_id,))
        self.assertTrue(product_id)

    def test_seats_over_the_cap_are_refused_before_any_account_is_touched(self):
        self.enforce()
        self.set_plan("starter")
        with superuser() as cur:
            cur.execute("select count(*) from public.tenant_users where tenant_id = %s "
                        "and status in ('active','invited')", (T1,))
            seats = cur.fetchone()[0]
        starter = plans.definition_for("starter")
        full = plans.PlanInfo("starter", "Starter", starter.features,
                              {**starter.limits, plans.SEATS: seats})
        settings = self.settings
        with patch.object(plans, "tenant_plan", return_value=full):
            with self.assertRaises(Exception) as raised:
                members_service._enforce_seat_cap(settings, T1)
        self.assertIn("team members", str(getattr(raised.exception, "message", raised.exception)))
        with patch.object(plans, "tenant_plan", return_value=plans.definition_for("growth")):
            members_service._enforce_seat_cap(settings, T1)        # room: no error

    def test_caps_do_nothing_while_enforcement_is_off(self):
        self.enforce(False)
        self.set_plan("starter")
        for _ in range(3):
            self.assertEqual(self.post("/team/new", display_name="Extra Person").status_code, 302)


# ===========================================================================================
class CounterTests(PlanFixtureMixin, DashboardCase):
    def setUp(self):
        super().setUp()
        self._plan_fixture_setup()
        self.url = app_backend_test_url()

    def count(self, metric, tenant=T1, period=None):
        sql = ("select coalesce(sum(qty), 0) from public.tenant_usage_events "
               "where tenant_id = %s and metric = %s")
        params = [tenant, metric]
        if period:
            sql += " and period = %s"
            params.append(period)
        return int(self.rows(sql, tuple(params))[0][0])

    def test_one_event_counts_once_however_often_it_is_retried(self):
        self.assertTrue(usage.record(T1, usage.AI_REPLIES, "wamid.TEST1", self.url))
        for _ in range(3):
            self.assertFalse(usage.record(T1, usage.AI_REPLIES, "wamid.TEST1", self.url))
        self.assertEqual(self.count("ai_replies"), 1)
        self.assertTrue(usage.record(T1, usage.AI_REPLIES, "wamid.TEST2", self.url))
        self.assertEqual(self.count("ai_replies"), 2)

    def test_the_same_key_in_another_metric_or_tenant_is_a_different_event(self):
        usage.record(T1, usage.AI_REPLIES, "same-key", self.url)
        usage.record(T1, usage.BOOKINGS, "same-key", self.url)
        usage.record(T2, usage.AI_REPLIES, "same-key", self.url)
        self.assertEqual((self.count("ai_replies"), self.count("bookings"),
                          self.count("ai_replies", T2)), (1, 1, 1))

    def test_a_booking_counts_once_and_a_replayed_booking_does_not_count_again(self):
        from tests.test_bookings_db import MON8, NOW, OWNER, at   # noqa: PLC0415
        key = f"key-{uuid.uuid4()}"
        args = (self.customer, self.sid, self.s1, at(MON8, 10), "dashboard", key, OWNER)
        first = self.call(b.create_booking, *args, now=NOW)
        again = self.call(b.create_booking, *args, now=NOW)
        self.assertTrue(again["replayed"])
        self.assertEqual(self.count("bookings"), 1)
        self.assertEqual(self.rows("select event_key from public.tenant_usage_events "
                                   "where tenant_id = %s and metric = 'bookings'", (T1,)),
                         [(f"booking:{first['id']}",)])

    def test_counters_reset_at_the_tenant_timezone_month_boundary(self):
        self.set_config(timezone_name="Africa/Nairobi")
        late = datetime(2027, 1, 31, 20, 59, 59, tzinfo=UTC)         # 23:59:59 Nairobi
        early = late + timedelta(seconds=1)                           # 00:00:00 on 1 Feb
        usage.record(T1, usage.AI_REPLIES, "jan-1", self.url, at=late)
        usage.record(T1, usage.AI_REPLIES, "feb-1", self.url, at=early)
        usage.record(T1, usage.AI_REPLIES, "feb-2", self.url, at=early + timedelta(days=3))
        self.assertEqual(self.count("ai_replies", period="2027-01"), 1)
        self.assertEqual(self.count("ai_replies", period="2027-02"), 2)
        jan = usage.summary(T1, self.url, now=late)
        feb = usage.summary(T1, self.url, now=early)
        self.assertEqual({m["metric"]: m["used"] for m in jan["metrics"]}["ai_replies"], 1)
        self.assertEqual({m["metric"]: m["used"] for m in feb["metrics"]}["ai_replies"], 2)
        self.assertEqual(feb["resets_on"].isoformat(), "2027-03-01")
        # A tenant in Auckland (UTC+13 in January) is already in February at `late`.
        self.set_config(timezone_name="Pacific/Auckland")
        usage.record(T1, usage.AI_REPLIES, "nz-1", self.url, at=late)
        self.assertEqual(self.count("ai_replies", period="2027-02"), 3)

    def test_counting_never_breaks_the_caller_when_the_table_is_missing(self):
        class Missing(Exception):
            sqlstate = "42P01"
        usage.reset_availability()
        with patch.object(usage, "record_in", side_effect=Missing("relation does not exist")):
            self.assertFalse(usage.record(T1, usage.AI_REPLIES, "x", self.url))       # no raise
            self.assertFalse(usage.counters_available())                                # remembered
            self.assertFalse(usage.record(T1, usage.AI_REPLIES, "y", self.url))
        usage.reset_availability()
        with patch.object(usage, "record_in", side_effect=RuntimeError("boom")):
            self.assertFalse(usage.record(T1, usage.AI_REPLIES, "z", self.url))       # no raise

    def test_usage_of_one_tenant_is_invisible_to_another(self):
        usage.record(T1, usage.AI_REPLIES, "iso-1", self.url)
        usage.record(T1, usage.AI_REPLIES, "iso-2", self.url)
        a, b_ = usage.summary(T1, self.url), usage.summary(T2, self.url)
        self.assertEqual({m["metric"]: m["used"] for m in a["metrics"]}["ai_replies"], 2)
        self.assertEqual({m["metric"]: m["used"] for m in b_["metrics"]}["ai_replies"], 0)
        from saas.tenant_context import tenant_transaction   # noqa: PLC0415
        with tenant_transaction(T2, self.url) as cursor:      # RLS: T2 cannot even see T1's rows
            cursor.execute("select count(*) from public.tenant_usage_events where tenant_id = %s",
                           (T1,))
            self.assertEqual(cursor.fetchone()[0], 0)
            with self.assertRaises(Exception):
                cursor.execute("insert into public.tenant_usage_events (tenant_id, metric, "
                               "period, event_key) values (%s, 'bookings', '2027-01', 'x')", (T1,))

    def test_a_tenants_plan_never_affects_another_tenants_plan(self):
        self.enforce()
        self.set_plan("starter", T1)
        self.set_plan("business", T2)
        self.assertFalse(plans.plan_allows(T1, plans.QUOTATIONS, self.url))
        self.assertTrue(plans.plan_allows(T2, plans.QUOTATIONS, self.url))
        self.assertTrue(plans.plan_allows(T2, plans.BOT_QUALITY_COMPARE, self.url))
        self.assertEqual(plans.plan_limit(T1, plans.SEATS, self.url), 2)
        self.assertEqual(plans.plan_limit(T2, plans.SEATS, self.url), 15)


class SoftLimitTests(GateCase):
    def usage_page(self, path=""):
        return self.client.get(f"/t/{T1}{path}").get_data(as_text=True)

    def test_warnings_appear_at_80_and_at_100_percent_for_the_owner(self):
        self.enforce()
        self.set_plan("starter")                                   # 1,000 AI replies
        self.add_usage("ai_replies", 700)
        self.assertNotIn("data-usage-notice", self.usage_page("/"))
        self.add_usage("ai_replies", 100)                          # 800 = 80%
        page = self.usage_page("/")
        self.assertIn('data-usage-notice="ai_replies"', page)
        self.assertIn('data-level="warn"', page)
        self.add_usage("ai_replies", 200)                          # 1,000 = 100%
        page = self.usage_page("/")
        self.assertIn('data-level="limit"', page)
        self.assertIn("still being served", page)
        self.assertIn("Get more replies", page)

    def test_staff_do_not_get_the_owner_warnings(self):
        self.enforce()
        self.set_plan("starter")
        self.add_usage("ai_replies", 1200)
        from tests.saas_test_support import TENANT_ONE_STAFF_USER_ID   # noqa: PLC0415
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertNotIn("data-usage-notice", self.usage_page("/"))

    def test_the_usage_card_shows_plan_limits_used_and_reset_date(self):
        self.enforce()
        self.set_plan("growth")
        self.add_usage("ai_replies", 1234)
        page = self.usage_page("/settings")
        self.assertIn("data-usage-card", page)
        self.assertIn("<strong>Growth</strong>", page)
        self.assertRegex(page, r'(?s)data-usage-row="ai_replies".*?1,234.*?5,000')
        self.assertRegex(page, r'(?s)data-usage-row="bookings".*?Unlimited')
        self.assertRegex(page, r'data-usage-row="seats"')
        self.assertRegex(page, r'data-usage-row="catalogue_products"')
        self.assertRegex(page, r"figures reset on \d{2} \w{3} \d{4}")
        self.assertIn("KES 500 per 1,000", page)

    def test_over_the_limit_customers_are_still_served_and_nothing_is_blocked(self):
        self.enforce()
        self.set_plan("starter")
        self.add_usage("ai_replies", 5000)                          # 500% of the limit
        self.add_usage("bookings", 400)
        for feature in plans.OPEN_FEATURES:
            self.assertTrue(plans.plan_allows(T1, feature, app_backend_test_url()), feature)
        self.assertEqual(self.client.get(f"/t/{T1}/inbox").status_code, 200)
        self.assertEqual(self.client.get(f"/t/{T1}/enquiries").status_code, 200)
        data = usage.summary(T1, app_backend_test_url())
        row = {m["metric"]: m for m in data["metrics"]}
        self.assertEqual((row["ai_replies"]["state"], row["ai_replies"]["overage"]), ("over", 4000))
        self.assertEqual(row["bookings"]["overage"], 250)
        # a new booking is still accepted above 100% (soft limit)
        from tests.test_bookings_db import MON8, NOW, OWNER, at   # noqa: PLC0415
        booking = self.book(at(MON8, 11))
        self.assertEqual(booking["status"], "confirmed")

    def test_the_overage_is_reported_to_the_platform_admin_with_no_charging(self):
        self.set_plan("growth")
        self.add_usage("ai_replies", 5200)
        data = tenant_config.get_subscription(self.settings, T1)
        self.assertEqual(data["usage"]["overage"], {"ai_replies": 200})
        self.assertFalse(hasattr(tenant_config, "charge"))


# ===========================================================================================
class DowngradeTests(GateCase):
    TABLES = ("quotations", "whatsapp_templates", "broadcasts", "messaging_automations",
              "products", "booking_staff", "tenant_users", "customers", "conversations")

    def counts(self):
        out = {}
        for table in self.TABLES:
            out[table] = self.rows(f"select count(*) from public.{table} where tenant_id = %s",
                                   (T1,))[0][0]
        return out

    def test_growth_to_starter_keeps_all_data_and_makes_gated_items_unreachable(self):
        self.set_plan("growth")
        with superuser() as cur:
            cur.execute("insert into public.messaging_automations (tenant_id, kind, enabled) "
                        "values (%s, 'restock', true) on conflict (tenant_id, kind) do update "
                        "set enabled = true", (T1,))
        before = self.counts()
        self.enforce()
        self.set_plan("starter")
        for feature, routes in GATED_ROUTES.items():
            for method, path in routes:
                self.assertEqual(self.upgrade_marker(self.request(method, path)), feature)
        self.assertEqual(self.counts(), before)             # nothing deleted
        automation = self.rows("select enabled from public.messaging_automations "
                               "where tenant_id = %s and kind = 'restock'", (T1,))
        self.assertEqual(automation, [(True,)])             # settings kept
        self.set_plan("growth")                             # upgrading again: all back
        self.assertIsNone(self.upgrade_marker(self.request("GET", "/quotations")))
        self.assertEqual(self.counts(), before)

    def test_the_booking_advanced_form_fields_are_ignored_not_saved_on_starter(self):
        self.set_plan("starter")
        self.enforce()
        form = {"csrf_token": CSRF, "followup_after_hours": "9", "staff_see_own_only": "1"}
        with patch("platform_admin.services.bookings.save_booking_settings") as save:
            self.client.post(f"/t/{T1}/bookings/settings", data=form)
        passed = save.call_args[0][3]
        self.assertNotIn("followup_after_hours", passed)
        self.assertNotIn("staff_see_own_only", passed)
        self.set_plan("growth")
        with patch("platform_admin.services.bookings.save_booking_settings") as save:
            self.client.post(f"/t/{T1}/bookings/settings", data=form)
        self.assertIn("followup_after_hours", save.call_args[0][3])


class ExistingTenantTests(PlanFixtureMixin, DashboardCase):
    """Migration 0066's outcome on the seeded database."""

    def test_plan_rows_are_the_versioned_definitions(self):
        for code in plans.PLAN_ORDER:
            row = self.rows("select monthly_price, currency, limits from public.plans "
                            "where code = %s", (code,))
            self.assertEqual(len(row), 1, code)
            price, currency, limits = row[0]
            # Migration 0066 wrote the prices that were list prices then (history); the owner
            # changes public.plans by hand afterwards, so the code's current prices are not
            # what a freshly migrated database holds.
            self.assertEqual((int(price), currency), (plans.list_price_on(code, date.min), "KES"))
            self.assertEqual(plans.validate_limits(limits),
                             plans.validate_limits(plans.stored_limits(code)))

    def test_a_tenant_without_a_subscription_is_on_growth_and_nothing_it_uses_is_gated(self):
        self.enforce()
        orphan = str(uuid.uuid4())
        with superuser() as cur:
            cur.execute("insert into public.tenants (id, name, slug, status) values "
                        "(%s, 'Plan Orphan', %s, 'active')", (orphan, f"plan-orphan-{orphan[:8]}"))
        self.addCleanup(self.write, "delete from public.tenants where id = %s", (orphan,))
        info = plans.tenant_plan(orphan, app_backend_test_url(), fresh=True)
        self.assertEqual(info.code, "growth")
        for feature in plans.ALL_FEATURES:
            if feature != plans.BOT_QUALITY_COMPARE:   # Growth has everything but "compare"
                self.assertTrue(info.allows(feature), feature)
        self.assertEqual(info.limit(plans.AI_REPLIES), 5000)

    def test_the_migration_backfill_marks_founding_growth(self):
        sql = open("db/migrations/0066_plan_tiers.sql", encoding="utf-8").read()
        self.assertIn("true, 30, (now() + interval '12 months')::date", sql)
        self.assertIn("'active', 'manual'", sql)

    def test_platform_admin_can_set_a_tenants_plan_and_the_gate_follows(self):
        self.enforce()
        starter = self.rows("select id::text from public.plans where code = 'starter'")[0][0]
        growth = self.rows("select id::text from public.plans where code = 'growth'")[0][0]
        self._plan_fixture_setup()
        self.set_plan("growth")
        with tenant_admin(T1, app_backend_test_url()) as admin:
            admin.set_subscription(starter, "active")
        plans.clear_cache()
        self.assertFalse(plans.plan_allows(T1, plans.QUOTATIONS, app_backend_test_url()))
        with tenant_admin(T1, app_backend_test_url()) as admin:
            admin.set_subscription(growth, "active")
        plans.clear_cache()
        self.assertTrue(plans.plan_allows(T1, plans.QUOTATIONS, app_backend_test_url()))


# ===========================================================================================
# Worker gates: with enforcement on, a Starter tenant's queued work is skipped and logged.
@only_own_tests
class BroadcastWorkerGate(PlanFixtureMixin, tbc.BroadcastDatabaseTests):
    def test_a_starter_tenants_queued_broadcast_is_skipped_and_never_sent(self):
        self._plan_fixture_setup()
        draft = self._draft()
        self._confirm(draft["id"] if isinstance(draft, dict) else draft)
        broadcast_id = draft["id"] if isinstance(draft, dict) else draft
        self.enforce()
        self.set_plan("starter", T2)
        with self.assertLogs("saas.plans", level="INFO") as logs:
            outcomes = self._drain(broadcast_id)
        self.assertEqual(self.sent, [], "nothing may reach Meta")
        self.assertEqual(self.calls, 0)
        statuses = {v[0]: v[1] for v in self._recipients(broadcast_id).values()}
        self.assertNotIn("sent", statuses)
        reasons = {v[1] for v in self._recipients(broadcast_id).values() if v[0] == "skipped"}
        self.assertIn(plans.SKIP_REASON, reasons)
        self.assertTrue(any("plan gate" in line for line in logs.output), logs.output)
        self.assertNotIn("sent", outcomes)

    def test_a_growth_tenant_over_its_recipient_limit_still_sends(self):
        self._plan_fixture_setup()
        draft = self._draft()
        broadcast_id = draft["id"] if isinstance(draft, dict) else draft
        self._confirm(broadcast_id)
        self.enforce()
        self.set_plan("growth", T2)
        self.add_usage("broadcast_recipients", 2500, tenant=T2)     # 125% of 2,000: soft limit
        self._drain(broadcast_id)
        self.assertGreaterEqual(len(self.sent), 1)
        counted = self.rows("select count(*) from public.tenant_usage_events "
                            "where tenant_id = %s and metric = 'broadcast_recipients' "
                            "and event_key like 'broadcast:%%'", (T2,))[0][0]
        self.assertEqual(counted, len(self.sent))                     # one count per message sent


@only_own_tests
class QuotationFollowupWorkerGate(PlanFixtureMixin, ta.QuotationFollowupTests):
    def test_a_starter_tenants_scheduled_follow_up_is_skipped_and_never_sent(self):
        self._plan_fixture_setup()
        self._ready()
        self._due(1)
        self.enforce()
        self.set_plan("starter", T2)
        with self.assertLogs("saas.plans", level="INFO"):
            result = self._send()
        self.assertEqual((result.outcome, result.reason), ("skipped", plans.SKIP_REASON))
        self.assertEqual(self.sent, [])
        self.assertEqual(self._rows()[0][1], "skipped")

    def test_the_same_follow_up_is_sent_on_growth(self):
        self._plan_fixture_setup()
        self._ready()
        self._due(1)
        self.enforce()
        self.set_plan("growth", T2)
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(len(self.sent), 1)


@only_own_tests
class RestockWorkerGate(PlanFixtureMixin, ta.RestockTests):
    def test_a_starter_tenants_restock_work_is_skipped_and_never_sent(self):
        self._plan_fixture_setup()
        sub_id = self._subscribe()
        sent_before = len(self.sent)
        self._availability("IN_STOCK")
        self._sql_any("update public.restock_subscriptions set next_check_at = now() - interval "
                      "'1 minute' where id = %s", sub_id)
        self.enforce()
        self.set_plan("starter", T2)
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("skipped", plans.SKIP_REASON))
        self.assertEqual(len(self.sent), sent_before)
        self.assertEqual(self._subs()[0][1], "cancelled")         # settled, never sent
        # Upgrading later must not revive the settled notification into a send.
        self.set_plan("growth", T2)
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(len(self.sent), sent_before)

    def test_a_starter_tenant_is_never_offered_a_restock_notification(self):
        self._plan_fixture_setup()
        self._enable("restock")
        self.enforce()
        self.set_plan("starter", T2)
        self.assertIsNone(self._offer())
        self.assertEqual(self.sent, [])


@only_own_tests
class StaffAlertWorkerGate(PlanFixtureMixin, tsa.StaffSenderCase):
    def test_a_starter_tenants_staff_alert_is_skipped_and_never_sent(self):
        self._plan_fixture_setup()
        row = self.alert_row(self.booking())
        self.enforce()
        self.set_plan("starter")
        with self.assertLogs("saas.plans", level="INFO"):
            result = self.send_staff()
        self.assertEqual((result.outcome, result.reason), ("skipped", plans.SKIP_REASON))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.alert_state(row)[:2], ("skipped", plans.SKIP_REASON))

    def test_a_starter_tenants_daily_schedule_is_skipped_too(self):
        self._plan_fixture_setup()
        self.booking()
        day = self.start.astimezone(tsa.NAIROBI).date()
        row = self.digest_row(day)
        self.enforce()
        self.set_plan("starter")
        result = self.send_staff()
        self.assertEqual((result.outcome, result.reason), ("skipped", plans.SKIP_REASON))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.alert_state(row, "booking_staff_digests")[:2],
                         ("skipped", plans.SKIP_REASON))

    def test_the_same_alert_is_sent_on_growth(self):
        self._plan_fixture_setup()
        self.alert_row(self.booking())
        self.enforce()
        self.set_plan("growth")
        self.assertEqual(self.send_staff().outcome, "sent")
        self.assertEqual(len(self.sent), 1)


@only_own_tests
class FollowupRebookWorkerGate(PlanFixtureMixin, tfr.PostVisitSenderCase):
    def test_a_starter_tenants_followup_and_rebook_are_skipped_and_never_sent(self):
        self._plan_fixture_setup()
        self.enforce()
        for kind in ("followup", "rebook"):
            with self.subTest(kind=kind):
                self.set_plan("growth")
                booking, rid = self.ready(kind, start=self.past - timedelta(days=2))
                self.set_plan("starter")
                result = self.send()
                self.assertEqual((result.outcome, result.reason), ("skipped", plans.SKIP_REASON))
                self.assertEqual(self.sent, [])
                self.assertEqual(self.state(rid)[:2], ("skipped", plans.SKIP_REASON))

    def test_the_same_followup_is_sent_on_growth(self):
        self._plan_fixture_setup()
        self.enforce()
        self.set_plan("growth")
        booking, rid = self.ready("followup")
        self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(len(self.sent), 1)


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


# ===========================================================================================
# Review round 1 (T1032 r1): reminder templates, booking-advanced at the point of use, caps under
# concurrency.
from tests import test_booking_reminders as tbr                      # noqa: E402
from tests import test_bookings_own_calendar as toc                  # noqa: E402
from platform_admin.services import automations as automations_service  # noqa: E402
from platform_admin.services.validation import ServiceError          # noqa: E402

CUSTOM_AUTHOR = "aaaaaaaa-0000-4000-8000-000000000001"              # a tenant user id (seed owner)


@only_own_tests
class StarterReminderTemplateTests(PlanFixtureMixin, tbr.SenderCase):
    """Booking reminders are on every plan, but Starter uses Samma-made templates only. Samma-made
    = created_by is null (a template a tenant user creates always records that user)."""

    KIND = core_kind = "booking_reminder_24h"

    def setUp(self):
        super().setUp()
        self._plan_fixture_setup()

    def _custom(self):
        template_id = self.template()
        self.write("update public.whatsapp_templates set created_by = %s where id = %s",
                   (CUSTOM_AUTHOR, template_id))
        return template_id

    def _assign(self, template_id):
        automations_service.assign_template(self.settings, self.TENANT, CUSTOM_AUTHOR, self.KIND,
                                            template_id)

    def test_starter_cannot_assign_its_own_template_but_can_assign_a_samma_made_one(self):
        self.enforce()
        self.set_plan("starter", self.TENANT)
        with self.assertRaises(ServiceError) as raised:
            self._assign(self._custom())
        self.assertEqual(raised.exception.status, 403)
        self.assertIn("Samma-made", raised.exception.message)
        samma = self.template()                                   # created_by is null
        self._assign(samma)
        self.assertEqual(self.rows("select template_id::text from public.messaging_automations "
                                   "where tenant_id = %s and kind = %s", (self.TENANT, self.KIND)),
                         [(samma,)])

    def test_growth_and_business_may_assign_their_own_template(self):
        self.enforce()
        for code in ("growth", "business"):
            self.set_plan(code, self.TENANT)
            self._assign(self._custom())

    def test_a_custom_template_assigned_before_a_downgrade_is_not_sent_but_is_kept(self):
        custom = self._custom()
        self.set_plan("growth", self.TENANT)
        self.enable("reminder_24h", template_id=custom)
        self.consent()
        rid = self.row(self.booking(), "reminder_24h")
        self.enforce()
        self.set_plan("starter", self.TENANT)
        self.assertEqual(self.send().reason, plans.SKIP_REASON)
        self.assertEqual(self.state(rid)[:2], ("skipped", plans.SKIP_REASON))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.rows("select template_id::text from public.messaging_automations "
                                   "where tenant_id = %s and kind = %s", (self.TENANT, self.KIND)),
                         [(custom,)])                              # the choice is kept

    def test_a_samma_made_template_is_still_sent_on_starter(self):
        self.enable("reminder_24h", template_id=self.template())
        self.consent()
        self.row(self.booking(), "reminder_24h")
        self.enforce()
        self.set_plan("starter", self.TENANT)
        self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(len(self.sent), 1)

    def test_with_enforcement_off_a_custom_template_is_sent_as_before(self):
        self.enable("reminder_24h", template_id=self._custom())
        self.consent()
        self.row(self.booking(), "reminder_24h")
        self.enforce(False)
        self.set_plan("starter", self.TENANT)
        self.assertEqual(self.send().outcome, "sent")


@only_own_tests
class OwnCalendarDowngradeTests(PlanFixtureMixin, toc.OwnCalendarCase):
    """staff_see_own_only is a booking-advanced behaviour: enforced where it applies."""

    def setUp(self):
        super().setUp()
        self._plan_fixture_setup()

    def test_after_a_downgrade_the_stored_switch_is_ignored_but_kept_then_applies_again(self):
        self.rule(True)
        self.set_plan("growth")
        self.enforce()
        self.login(toc.STAFF_USER)
        self.assertEqual(self.get(f"/{self.theirs_id}").status_code, 404)    # Growth: rule applies
        self.set_plan("starter")
        self.assertEqual(self.get(f"/{self.theirs_id}").status_code, 200)    # Starter: ignored
        self.assertIs(self.config()["bookings"]["staff_see_own_only"], True)  # value kept
        self.set_plan("business")
        self.assertEqual(self.get(f"/{self.theirs_id}").status_code, 404)

    def test_with_enforcement_off_the_switch_applies_on_every_plan(self):
        self.rule(True)
        self.enforce(False)
        self.set_plan("starter")
        self.login(toc.STAFF_USER)
        self.assertEqual(self.get(f"/{self.theirs_id}").status_code, 404)

    def test_an_unreadable_plan_keeps_the_restriction(self):
        self.rule(True)
        self.enforce()
        self.login(toc.STAFF_USER)
        with patch.object(plans, "read_plan", side_effect=RuntimeError("boom")):
            self.assertEqual(self.get(f"/{self.theirs_id}").status_code, 404)


class ConcurrentCapTests(PlanFixtureMixin, DashboardCase):
    """Two simultaneous additions must not both pass the last free slot."""

    def setUp(self):
        super().setUp()
        self._plan_fixture_setup()
        self.addCleanup(plans.clear_cache)
        self.url = app_backend_test_url()

    def test_simultaneous_product_additions_cannot_exceed_the_cap(self):
        import threading  # noqa: PLC0415
        import time  # noqa: PLC0415

        self.enforce()
        existing = self.rows("select count(*) from public.products where tenant_id = %s", (T1,))[0][0]
        starter = plans.definition_for("starter")
        one_left = plans.PlanInfo("starter", "Starter", starter.features,
                                  {**starter.limits, plans.CATALOGUE_PRODUCTS: existing + 1})
        real = plans.read_plan

        def slow_read(cursor):
            info = real(cursor)
            time.sleep(0.4)             # widen the window between the check and the insert
            return one_left

        names = [f"Race Cake {uuid.uuid4().hex[:8]}" for _ in range(2)]
        self.addCleanup(self.write, "delete from public.products where name = any(%s)", (names,))
        outcomes, barrier = [], threading.Barrier(2)

        def add(name):
            barrier.wait()
            try:
                with tenant_admin(T1, self.url) as admin:
                    admin.create_product(name)
                outcomes.append("added")
            except plans.PlanLimitError:
                outcomes.append("refused")

        with patch.object(plans, "read_plan", side_effect=slow_read):
            threads = [threading.Thread(target=add, args=(n,)) for n in names]
            [t.start() for t in threads]
            [t.join(30) for t in threads]
        self.assertEqual(sorted(outcomes), ["added", "refused"])
        self.assertEqual(self.rows("select count(*) from public.products where tenant_id = %s",
                                   (T1,))[0][0], existing + 1)

    def test_the_seat_lock_serialises_simultaneous_additions_for_one_tenant(self):
        import threading  # noqa: PLC0415
        import time  # noqa: PLC0415

        from tests.saas_test_support import platform_admin_test_url  # noqa: PLC0415

        url = platform_admin_test_url()
        if not url:
            self.skipTest("no platform-admin test connection")
        self.enforce()
        inside, overlap, barrier = [], [], threading.Barrier(2)

        def work():
            barrier.wait()
            with plans.cap_lock(T1, plans.SEATS, url):
                inside.append(1)
                if len(inside) > 1:
                    overlap.append(True)
                time.sleep(0.5)
                inside.pop()

        threads = [threading.Thread(target=work) for _ in range(2)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual(overlap, [])
        # The lock is released afterwards (even on a parked connection): taking it again is instant.
        started = time.monotonic()
        with plans.cap_lock(T1, plans.SEATS, url):
            pass
        self.assertLess(time.monotonic() - started, 5)

    def test_the_seat_lock_is_a_noop_while_enforcement_is_off(self):
        self.enforce(False)
        with plans.cap_lock(T1, plans.SEATS, "postgresql://nobody@127.0.0.1:1/never"):
            pass
