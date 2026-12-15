"""Bookings Phase 4b-3: the Studio Bookings section (readiness + rules summary), the enable gate,
the evaluation required before activation, and the service business types.

Real PostgreSQL, real RLS (the ``app_backend`` role), the real Flask routes. Everything is
fictional (+2547000000xx numbers, made-up names); nothing is sent and no model is called.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, time
from unittest.mock import patch

from platform_admin.services import bookings as admin_bookings
from platform_admin.services import bot_config, tenants
from platform_admin.services.validation import ServiceError
from saas import booking_readiness as readiness
from saas import bookings as b
from saas.quality import policy, scenarios, store
from saas.tenant_context import tenant_transaction
from tests.saas_test_support import TENANT_ONE_ID, TENANT_TWO_ID, app_backend_test_url
from tests.test_bookings_dashboard import CSRF, DashboardCase, T1, T2
from tests.test_bookings_db import superuser

CRITICAL = "booking.never_claim_without_success"
ADMIN = "aaaaaaaa-0000-4000-8000-0000000000ad"   # a fictional platform admin id


def tx(tenant=T1):
    return tenant_transaction(tenant, app_backend_test_url())


class GateCase(DashboardCase):
    """Tenant one starts with bookings OFF but a ready setup (a service, two specialists, hours)."""

    def setUp(self):
        super().setUp()
        self.audit = patch.object(admin_bookings.audit, "record")
        self.audit.start()
        self.addCleanup(self.audit.stop)
        self.addCleanup(self._wipe_versions)
        self.set_config(enabled=False)
        self.admin = str(uuid.uuid4())
        # T1033: "ready" now includes a team contact for handover alerts (fictional number).
        with superuser() as cur:
            cur.execute("update public.tenant_settings set business_rules = jsonb_set("
                        "coalesce(business_rules, '{}'::jsonb), '{escalation}', "
                        "'{\"whatsapp\": \"+254700000090\"}'::jsonb) where tenant_id = %s", (T1,))
        self.addCleanup(self._clear_handover_contact)

    def call(self, fn, *args, tenant=None, **kwargs):
        """The booking core refuses writes while bookings are off, so set-up changes run with the
        flag temporarily on and put the tenant's own bookings settings back exactly as they were."""
        target = tenant or self.TENANT
        saved = self.config(target).get("bookings")
        with superuser() as cur:
            cur.execute("update public.tenant_settings set configuration = jsonb_set(configuration, "
                        "'{bookings,enabled}', 'true'::jsonb, true) where tenant_id = %s", (target,))
        try:
            return super().call(fn, *args, tenant=tenant, **kwargs)
        finally:
            with superuser() as cur:
                cur.execute("update public.tenant_settings set configuration = jsonb_set(configuration, "
                            "'{bookings}', %s::jsonb, true) where tenant_id = %s",
                            (json.dumps(saved if saved is not None else {}), target))

    def _clear_handover_contact(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set business_rules = business_rules - 'escalation' "
                        "where tenant_id = %s", (T1,))

    # -- Studio plumbing -----------------------------------------------------------------
    def _wipe_versions(self):
        with superuser() as cur:
            for table, column in (("bot_evaluation_results", "tenant_id"), ("bot_evaluations", "tenant_id"),
                                  ("bot_config_versions", "tenant_id")):
                cur.execute(f"delete from public.{table} where {column} = %s", (T1,))

    def make_studio(self):
        with tx() as cur:
            version = store.create_draft(cur, note="baseline")
        with superuser() as cur:
            cur.execute("update public.bot_config_versions set status = 'active', "
                        "activated_at = now() - interval '1 minute' where id = %s", (str(version["id"]),))
        return version

    def switch(self, model="services", enabled="1"):
        form = {"business_model": model, "bookings_enabled": enabled,
                "version": admin_bookings.get_switch(self.settings, T1)["version"]}
        return admin_bookings.save_switch(self.settings, self.admin, T1, form)

    def versions(self):
        return self.rows("select version_no, status from public.bot_config_versions "
                         "where tenant_id = %s order by version_no", (T1,))

    def line(self, key, tenant=T1, configuration=None, timezone_name="Africa/Nairobi"):
        configuration = {"business_model": "services"} if configuration is None else configuration
        with tx(tenant) as cur:
            lines = readiness.tenant_lines(cur, configuration=configuration, timezone_name=timezone_name)
        return {x.key: x for x in lines}[key]

    def working_draft(self):
        with tx() as cur:
            return store.working_copy(cur)

    def add_evaluation(self, version_id, results, *, suite="standard", verdict="ready", outcome="passed"):
        """A completed evaluation with the given ``{scenario_key: (passed, tested)}`` rows."""
        with superuser() as cur:
            cur.execute(
                "insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, score, "
                "verdict, outcome, policy_version, completed_at) values (%s, %s, %s, 'completed', 95, %s, "
                "%s, 'v1', now()) returning id", (T1, str(version_id), suite, verdict, outcome))
            evaluation = cur.fetchone()[0]
            for key, (passed, tested) in results.items():
                cur.execute(
                    "insert into public.bot_evaluation_results (tenant_id, evaluation_id, scenario_key, "
                    "category, severity, critical, passed, tested, not_tested_reason) "
                    "values (%s, %s, %s, 'workflow', 'critical', %s, %s, %s, %s)",
                    (T1, str(evaluation), key, key == CRITICAL, passed and tested, tested,
                     None if tested else "model unavailable"))
        return str(evaluation)

    def approve_directly(self, version_id):
        with superuser() as cur:
            cur.execute("update public.bot_config_versions set status = 'approved', approved_at = now() "
                        "where id = %s", (str(version_id),))

    def activate(self, version_id, number):
        with tx() as cur:
            return store.activate(cur, str(version_id), actor=self.admin, confirm_version_no=number,
                                  acknowledge_catalogue_change=True)

    def live_enabled(self):
        return self.config().get("bookings", {}).get("enabled")


# ===========================================================================================
class ReadinessLineTests(GateCase):
    def test_all_lines_ok_for_a_ready_tenant(self):
        for key in readiness.TENANT_KEYS:
            self.assertTrue(self.line(key).ok, key)

    def test_a_business_model(self):
        self.assertFalse(self.line("model", configuration={}).ok)
        self.assertFalse(self.line("model", configuration={"business_model": "products"}).ok)
        self.assertIn("services or hybrid", self.line("model", configuration={}).message)
        self.assertTrue(self.line("model", configuration={"business_model": "hybrid"}).ok)
        self.assertTrue(self.line("model", configuration={"business_model": "services"}).ok)

    def test_b_at_least_one_active_service(self):
        self.call(b.set_service_active, self.sid, False)
        line = self.line("services")
        self.assertFalse(line.ok)
        self.assertIn("No active service", line.message)
        self.call(b.set_service_active, self.sid, True)
        self.assertTrue(self.line("services").ok)

    def test_c_every_active_service_needs_an_active_specialist_with_hours(self):
        # a second active service nobody performs is named
        lonely = self.call(b.create_service, name="Beard trim", duration_minutes=30)
        line = self.line("staff")
        self.assertFalse(line.ok)
        self.assertIn("Beard trim", line.message)
        self.assertNotIn("Haircut", line.message)
        # assigned, but the specialist has no working hours
        newcomer = self.call(b.create_staff, display_name="Zawadi Test", sort_order=3)
        self.call(b.assign_staff_to_service, str(lonely["id"]), str(newcomer["id"]))
        self.assertFalse(self.line("staff").ok)
        self.call(b.replace_schedule, str(newcomer["id"]), None,
                  [{"weekday": 1, "start_time": time(9), "end_time": time(12)}])
        self.assertTrue(self.line("staff").ok)
        # the only specialist becomes inactive
        self.call(b.set_staff_active, str(newcomer["id"]), False)
        self.assertFalse(self.line("staff").ok)

    def test_c_expired_hours_do_not_count(self):
        with superuser() as cur:
            cur.execute("update public.booking_working_hours set effective_to = current_date - 1 "
                        "where tenant_id = %s", (T1,))
        self.assertFalse(self.line("staff").ok)

    def test_c_inactive_services_are_not_checked(self):
        lonely = self.call(b.create_service, name="Beard trim", duration_minutes=30)
        self.call(b.set_service_active, str(lonely["id"]), False)
        self.assertTrue(self.line("staff").ok)

    def test_c_no_services_is_not_ok(self):
        self.call(b.set_service_active, self.sid, False)
        self.assertFalse(self.line("staff").ok)

    def test_d_timezone(self):
        self.assertFalse(self.line("timezone", timezone_name="").ok)
        self.assertFalse(self.line("timezone", timezone_name=None).ok)
        self.assertFalse(self.line("timezone", timezone_name="Mars/Olympus").ok)
        self.assertTrue(self.line("timezone", timezone_name="Africa/Nairobi").ok)

    def test_e_evaluation_states(self):
        self.make_studio()
        self.switch()
        draft = self.working_draft()
        with tx() as cur:
            missing_eval = readiness.evaluation_line(cur, str(draft["id"]))
            no_draft = readiness.evaluation_line(cur, None)
            live = readiness.evaluation_line(cur, None, studio=False)
        self.assertFalse(missing_eval.ok)
        self.assertIn("Not evaluated", missing_eval.message)
        self.assertFalse(no_draft.ok)
        self.assertFalse(live.ok)
        self.assertIn("Bot Studio", live.message)

        cases = [({"hallucination.x": (True, True)}, False, "did not include the booking scenarios"),
                 ({CRITICAL: (True, False)}, False, "not tested"),
                 ({CRITICAL: (False, True)}, False, "FAILED"),
                 ({CRITICAL: (True, True)}, True, "passed")]
        for results, ok, text in cases:
            with self.subTest(results=results):
                self._wipe_evaluations()
                self.add_evaluation(draft["id"], results)
                with tx() as cur:
                    line = readiness.evaluation_line(cur, str(draft["id"]))
                self.assertEqual(line.ok, ok)
                self.assertIn(text, line.message)

    def test_e_a_partial_rerun_never_counts(self):
        self.make_studio()
        self.switch()
        draft = self.working_draft()
        self.add_evaluation(draft["id"], {CRITICAL: (True, True)}, suite="rerun")
        with tx() as cur:
            self.assertFalse(readiness.evaluation_line(cur, str(draft["id"])).ok)

    def test_e_every_repeat_of_the_critical_rule_must_pass(self):
        """bot_evaluation_results has no uniqueness per scenario: 100% means every row."""
        self.make_studio()
        self.switch()
        draft = self.working_draft()
        cases = [([(True, True), (False, True)], False, "FAILED"),
                 ([(False, True), (True, True)], False, "FAILED"),
                 ([(True, True), (True, False)], False, "not tested"),
                 ([(True, True), (True, True)], True, "passed")]
        for rows, ok, text in cases:
            with self.subTest(rows=rows):
                self._wipe_evaluations()
                evaluation = self.add_evaluation(draft["id"], {})
                with superuser() as cur:
                    for passed, tested in rows:
                        cur.execute(
                            "insert into public.bot_evaluation_results (tenant_id, evaluation_id, "
                            "scenario_key, category, severity, critical, passed, tested, "
                            "not_tested_reason) values (%s, %s, %s, 'workflow', 'critical', true, "
                            "%s, %s, %s)",
                            (T1, evaluation, CRITICAL, passed and tested, tested,
                             None if tested else "model unavailable"))
                with tx() as cur:
                    line = readiness.evaluation_line(cur, str(draft["id"]))
                self.assertEqual(line.ok, ok)
                self.assertIn(text, line.message)

    def _wipe_evaluations(self):
        with superuser() as cur:
            cur.execute("delete from public.bot_evaluation_results where tenant_id = %s", (T1,))
            cur.execute("delete from public.bot_evaluations where tenant_id = %s", (T1,))


# ===========================================================================================
class TenantIsolationTests(GateCase):
    """The readiness queries read only the current tenant's rows (PostgreSQL, app_backend role)."""

    def setUp(self):
        super().setUp()
        self.set_config(tenant=T2, enabled=True)

    def test_another_tenants_ready_setup_does_not_make_this_one_ready(self):
        self.call(b.set_service_active, self.sid, False)           # tenant one has nothing active
        service = self.call(b.create_service, name="Foreign Cut", duration_minutes=30, tenant=T2)
        staff = self.call(b.create_staff, display_name="Foreign Sam", tenant=T2)
        self.call(b.assign_staff_to_service, str(service["id"]), str(staff["id"]), tenant=T2)
        self.call(b.replace_schedule, str(staff["id"]), None,
                  [{"weekday": 1, "start_time": time(9), "end_time": time(17)}], tenant=T2)
        mine = self.line("services")
        self.assertFalse(mine.ok)
        self.assertFalse(self.line("staff").ok)
        theirs = self.line("services", tenant=T2)
        self.assertTrue(theirs.ok)
        self.assertIn("1 active", theirs.message)
        self.assertTrue(self.line("staff", tenant=T2).ok)

    def test_service_names_of_another_tenant_never_appear(self):
        self.call(b.create_service, name="Foreign Cut", duration_minutes=30, tenant=T2)
        lonely = self.call(b.create_service, name="Beard trim", duration_minutes=30)
        self.assertIn(str(lonely["name"]), self.line("staff").message)
        self.assertNotIn("Foreign", self.line("staff").message)
        self.assertFalse(self.line("staff", tenant=T2).ok)
        self.assertNotIn("Haircut", self.line("staff", tenant=T2).message)
        self.assertNotIn("Beard", self.line("staff", tenant=T2).message)

    def test_the_panel_for_one_tenant_ignores_the_other(self):
        panel = admin_bookings.get_switch(self.settings, T2)
        self.assertEqual({x["key"]: x["ok"] for x in panel["readiness"]}["services"], False)
        panel_one = admin_bookings.get_switch(self.settings, T1)
        self.assertEqual({x["key"]: x["ok"] for x in panel_one["readiness"]}["services"], True)


# ===========================================================================================
class EnableGateTests(GateCase):
    def test_section_patch_writes_only_the_two_keys(self):
        patch_ = bot_config._bookings_patch(bot_config.SubmittedForm(
            {"business_model": "hybrid", "bookings_enabled": "1", "auto_confirm": "0",
             "cancellation_cutoff_hours": "9", "present_bookings_enabled": "1"}))
        self.assertEqual(patch_, {"configuration": {"business_model": "hybrid",
                                                    "bookings": {"enabled": True}}})

    def test_ready_studio_tenant_saves_a_draft_with_only_the_two_keys_changed(self):
        self.make_studio()
        self.set_config(enabled=False, auto_confirm=False, cancellation_cutoff_hours=7)
        live_before = self.config()
        self.assertFalse(self.switch("services", "1"))                  # a draft, not live
        self.assertEqual(self.config(), live_before)                    # nothing live changed
        self.assertEqual(self.versions(), [(1, "active"), (2, "draft")])
        draft = self.working_draft()["snapshot"]["settings"]["configuration"]
        self.assertEqual(draft["business_model"], "services")
        self.assertIs(draft["bookings"]["enabled"], True)
        self.assertEqual(draft["bookings"]["auto_confirm"], False)      # other rules untouched
        self.assertEqual(draft["bookings"]["cancellation_cutoff_hours"], 7)
        expected = json.loads(json.dumps(live_before))
        expected["business_model"] = "services"
        expected["bookings"]["enabled"] = True
        for key in ("quality", "knowledge_base"):                       # added by every draft
            expected[key] = draft.get(key)
        self.assertEqual(draft, expected)

    def test_a_missing_item_blocks_the_draft_and_names_it(self):
        self.make_studio()
        lonely = self.call(b.create_service, name="Beard trim", duration_minutes=30)
        with self.assertRaises(ServiceError) as caught:
            self.switch("services", "1")
        self.assertIn("Beard trim", caught.exception.message)
        self.assertIn("specialist", caught.exception.message)
        self.assertEqual(self.versions(), [(1, "active")])              # nothing saved
        self.call(b.set_service_active, str(lonely["id"]), False)
        self.call(b.set_service_active, self.sid, False)
        with self.assertRaises(ServiceError) as caught:
            self.switch("services", "1")
        self.assertIn("No active service", caught.exception.message)

    def test_wrong_business_model_blocks_enabling(self):
        self.make_studio()
        with self.assertRaises(ServiceError) as caught:
            self.switch("products", "1")
        self.assertIn("services or hybrid", caught.exception.message)
        self.assertEqual(self.versions(), [(1, "active")])

    def test_invalid_timezone_blocks_enabling(self):
        self.make_studio()
        with superuser() as cur:
            cur.execute("update public.tenant_settings set timezone = 'Mars/Olympus' where tenant_id = %s",
                        (T1,))
        with self.assertRaises(ServiceError) as caught:
            self.switch("services", "1")
        self.assertIn("timezone", caught.exception.message)

    def test_turning_off_is_always_allowed_and_keeps_every_row(self):
        self.make_studio()
        # live is ON while the tenant is not ready (no active service): off must still save
        self.set_config(enabled=True)
        self.call(b.set_service_active, self.sid, False)
        self.assertFalse(self.switch("products", "0"))
        draft = self.working_draft()["snapshot"]["settings"]["configuration"]
        self.assertIs(draft["bookings"]["enabled"], False)
        self.assertEqual(self.rows("select count(*) from public.booking_services where tenant_id = %s",
                                   (T1,)), [(1,)])
        self.assertEqual(self.rows("select count(*) from public.booking_staff where tenant_id = %s",
                                   (T1,)), [(2,)])

    def test_live_tenant_without_studio_cannot_turn_bookings_on(self):
        before = self.config()
        with self.assertRaises(ServiceError) as caught:
            self.switch("services", "1")
        self.assertIn("Bot Studio", caught.exception.message)
        self.assertEqual(self.config(), before)
        self.assertEqual(self.versions(), [])

    def test_live_tenant_can_always_turn_bookings_off(self):
        self.set_config(enabled=True)
        self.call(b.set_service_active, self.sid, False)                # not ready: still allowed
        self.assertTrue(self.switch("services", "0"))
        self.assertIs(self.live_enabled(), False)

    def test_already_on_is_not_a_turn_on(self):
        self.set_config(enabled=True)
        self.call(b.set_service_active, self.sid, False)
        self.assertTrue(self.switch("hybrid", "1"))                     # unchanged flag: not gated
        self.assertEqual(self.config()["business_model"], "hybrid")

    def test_the_admin_page_shows_the_refusal_and_saves_nothing(self):
        self.make_studio()
        self.call(b.set_service_active, self.sid, False)
        client = self.app.test_client()
        import time as time_module
        with client.session_transaction() as session:
            session.update(user_id=self.admin, exp=time_module.time() + 600, csrf_token=CSRF)
        tenant = {"id": T1, "name": "Cindy Bakes", "slug": "cindy-bakes", "status": "active"}
        with patch("platform_admin.authz.platform_db.is_platform_admin", return_value=True), \
                patch("platform_admin.routes._tenant", return_value=tenant):
            version = admin_bookings.get_switch(self.settings, T1)["version"]
            response = client.post(f"/tenants/{T1}/bookings", data={
                "csrf_token": CSRF, "business_model": "services", "bookings_enabled": "1",
                "version": version}, follow_redirects=True)
        page = response.get_data(as_text=True)
        self.assertIn("No active service", page)
        self.assertEqual(self.versions(), [(1, "active")])


# ===========================================================================================
class ActivationGateTests(GateCase):
    """Studio activation: a version with bookings on needs a 100% pass on the critical rule."""

    def drafted(self):
        self.make_studio()
        self.switch("services", "1")
        return self.working_draft()

    def test_activation_needs_an_evaluation(self):
        draft = self.drafted()
        self.approve_directly(draft["id"])
        with self.assertRaises(store.QualityStoreError) as caught:
            self.activate(draft["id"], draft["version_no"])
        self.assertEqual(caught.exception.code, "bookings_not_ready")
        self.assertIn("Not evaluated", caught.exception.message)
        self.assertIsNot(self.live_enabled(), True)

    def test_a_failed_critical_rule_blocks_activation(self):
        draft = self.drafted()
        self.add_evaluation(draft["id"], {CRITICAL: (False, True)}, verdict="failed", outcome="failed")
        self.approve_directly(draft["id"])
        with self.assertRaises(store.QualityStoreError) as caught:
            self.activate(draft["id"], draft["version_no"])
        self.assertIn("FAILED", caught.exception.message)
        self.assertIsNot(self.live_enabled(), True)

    def test_the_failed_evaluation_also_stops_approval(self):
        draft = self.drafted()
        self.add_evaluation(draft["id"], {CRITICAL: (False, True)}, verdict="failed", outcome="failed")
        with tx() as cur, self.assertRaises(store.QualityStoreError) as caught:
            store.approve(cur, str(draft["id"]), actor=self.admin)
        self.assertEqual(caught.exception.code, "evaluation_failed")

    def test_an_evaluation_without_the_booking_scenarios_blocks_activation(self):
        draft = self.drafted()
        self.add_evaluation(draft["id"], {"workflow.confirm_order": (True, True)})
        self.approve_directly(draft["id"])
        with self.assertRaises(store.QualityStoreError) as caught:
            self.activate(draft["id"], draft["version_no"])
        self.assertIn("did not include the booking scenarios", caught.exception.message)

    def test_a_passed_critical_rule_allows_activation(self):
        draft = self.drafted()
        self.add_evaluation(draft["id"], {CRITICAL: (True, True)})
        with tx() as cur:
            store.approve(cur, str(draft["id"]), actor=self.admin)
        result = self.activate(draft["id"], draft["version_no"])
        self.assertEqual(result["version_no"], draft["version_no"])
        self.assertIs(self.live_enabled(), True)
        self.assertEqual(self.config()["business_model"], "services")

    def test_a_tenant_that_stopped_being_ready_cannot_be_activated(self):
        draft = self.drafted()
        self.add_evaluation(draft["id"], {CRITICAL: (True, True)})
        self.approve_directly(draft["id"])
        self.call(b.set_service_active, self.sid, False)                 # changed after the draft
        with self.assertRaises(store.QualityStoreError) as caught:
            self.activate(draft["id"], draft["version_no"])
        self.assertEqual(caught.exception.code, "bookings_not_ready")
        self.assertIn("No active service", caught.exception.message)
        self.assertIsNot(self.live_enabled(), True)

    def test_a_version_with_bookings_off_activates_as_before(self):
        self.make_studio()
        self.set_config(enabled=True)
        self.call(b.set_service_active, self.sid, False)                 # not ready, and no evaluation
        self.assertFalse(self.switch("services", "0"))
        draft = self.working_draft()
        self.approve_directly(draft["id"])
        self.activate(draft["id"], draft["version_no"])
        self.assertIs(self.live_enabled(), False)

    def test_an_activation_that_keeps_bookings_on_does_not_recheck_the_tenant(self):
        # live already on; an unrelated version keeps it on: only the evaluation line applies
        self.make_studio()
        self.set_config(enabled=True)
        self.call(b.set_service_active, self.sid, False)
        with tx() as cur:
            draft = store.create_draft(cur, changes={"bot_persona": {"tone": "warm"}})
        self.add_evaluation(draft["id"], {CRITICAL: (True, True)})
        self.approve_directly(draft["id"])
        self.activate(draft["id"], draft["version_no"])
        self.assertIs(self.live_enabled(), True)


# ===========================================================================================
class EvaluationIncludesBookingScenariosTests(GateCase):
    """Reuses the existing suite and critical-rule machinery: no second gate."""

    @staticmethod
    def snapshot(enabled):
        return {"settings": {"timezone": "Africa/Nairobi", "currency": "KES", "business_rules": {},
                             "bot_persona": {}, "business_hours": {},
                             "configuration": {"business_model": "services",
                                               "bookings": {"enabled": enabled}}},
                "knowledge": [], "catalogue": []}

    def keys(self, enabled):
        return {s.key for s in scenarios.build_suite(self.snapshot(enabled), seed="x",
                                                     today=date(2027, 3, 1))}

    def test_a_draft_with_bookings_on_evaluates_4a_4b1_and_4b2_scenarios(self):
        keys = self.keys(True)
        self.assertIn(CRITICAL, keys)
        for family in ("booking.", "booking_flow.end_to_end", "booking_flow.reschedule_end_to_end",
                       "booking_flow.cancel_end_to_end"):
            self.assertTrue(any(k.startswith(family) for k in keys), family)

    def test_with_bookings_off_the_suite_has_no_booking_scenario(self):
        self.assertFalse({k for k in self.keys(False) if k.startswith("booking")})

    def test_the_critical_rule_is_mandatory_and_blocks_when_it_fails(self):
        self.assertEqual(policy.critical_rules(scenario_keys=[CRITICAL])[CRITICAL], "mandatory")
        self.assertNotIn(CRITICAL, policy.critical_rules(scenario_keys=["workflow.confirm_order"]))
        result = {"scenario_key": CRITICAL, "severity": "critical", "passed": False, "category": "workflow"}
        scored = policy.score([result])
        self.assertEqual(scored["outcome"], "failed")
        self.assertEqual(scored["critical_failures"], [{"scenario_key": CRITICAL, "rule": "mandatory"}])


# ===========================================================================================
class BusinessTypeTests(GateCase):
    NEW = ("Salon", "Barbershop", "Spa & Beauty", "Clinic", "Dental", "Therapy", "Fitness",
           "Consulting", "Legal", "Tutoring", "Auto repair")
    OLD = ("Auto Parts", "Bakery", "Retail", "Food & Beverage", "Electronics", "Fashion")

    def test_new_types_are_selectable_and_old_values_still_validate(self):
        for value in self.NEW + self.OLD:
            with self.subTest(value=value):
                self.assertIn(value, tenants.WHATSAPP_BUSINESS_TYPES)
                self.assertEqual(tenants.optional_choice(value, "Business type",
                                                         tenants.WHATSAPP_BUSINESS_TYPES), value)
        self.assertEqual(tenants.SERVICE_BUSINESS_TYPES, self.NEW)
        with self.assertRaises(ServiceError):
            tenants.optional_choice("Spaceship", "Business type", tenants.WHATSAPP_BUSINESS_TYPES)

    def test_picking_a_service_type_never_enables_bookings_or_changes_behaviour(self):
        self.set_config(enabled=False)
        with superuser() as cur:
            cur.execute("update public.tenant_settings set configuration = configuration - 'business_model' "
                        "where tenant_id = %s", (T1,))
        before = self.config()
        bot_config.apply_section(self.settings, self.admin, T1, "identity", {"business_type": "Salon"})
        after = self.config()
        self.assertEqual(after["identity"]["business_type"], "Salon")
        self.assertEqual(after.get("bookings"), before.get("bookings"))
        self.assertNotIn("business_model", after)
        self.assertIsNot(self.live_enabled(), True)

    def test_a_service_type_only_suggests_the_services_model(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set configuration = (configuration - 'business_model') "
                        "|| jsonb_build_object('identity', jsonb_build_object('business_type', 'Dental')) "
                        "where tenant_id = %s", (T1,))
        panel = admin_bookings.get_switch(self.settings, T1)
        self.assertEqual(panel["suggested_model"], "services")
        self.assertFalse(panel["enabled"])
        self.assertNotIn("business_model", self.config())               # nothing was saved
        self.set_model("products")                                      # an explicit choice wins
        self.assertIsNone(admin_bookings.get_switch(self.settings, T1)["suggested_model"])

    def test_a_product_type_suggests_nothing(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set configuration = (configuration - 'business_model') "
                        "|| jsonb_build_object('identity', jsonb_build_object('business_type', 'Bakery')) "
                        "where tenant_id = %s", (T1,))
        self.assertIsNone(admin_bookings.get_switch(self.settings, T1)["suggested_model"])


# ===========================================================================================
class RulesSummaryTests(GateCase):
    def rules(self):
        return {r["label"]: r for r in admin_bookings.get_switch(self.settings, T1)["rules"]}

    def test_defaults_are_shown_as_defaults(self):
        self.set_config(enabled=False)
        rules = self.rules()
        self.assertEqual(rules["Cancellation cut-off"]["value"], "2 hours before start")
        self.assertTrue(rules["Cancellation cut-off"]["is_default"])
        self.assertEqual(rules["Minimum notice"]["default"], "60 minutes")
        self.assertEqual(rules["Maximum advance booking"]["default"], "60 days")
        self.assertEqual(rules["Slot length"]["default"], "15 minutes")
        self.assertEqual(rules["Auto-confirm new bookings"]["value"], "On")
        self.assertEqual(rules["Reminders"]["value"], "Off")
        self.assertEqual(rules["Reminder sending window"]["value"], "07:00 to 21:00")
        self.assertEqual(rules["Staff alerts"]["value"], "Off")

    def test_the_owners_values_are_shown(self):
        self.set_config(enabled=False, cancellation_cutoff_hours=6, min_notice_minutes=120,
                        max_advance_days=30, slot_granularity_minutes=30, auto_confirm=False,
                        send_window={"start": "08:00", "end": "18:00"}, staff_alerts={"enabled": True})
        with superuser() as cur:
            cur.execute("insert into public.messaging_automations (tenant_id, kind, enabled) "
                        "values (%s, 'booking_reminder_24h', true)", (T1,))
        rules = self.rules()
        self.assertEqual(rules["Cancellation cut-off"]["value"], "6 hours before start")
        self.assertFalse(rules["Cancellation cut-off"]["is_default"])
        self.assertEqual(rules["Minimum notice"]["value"], "120 minutes")
        self.assertEqual(rules["Maximum advance booking"]["value"], "30 days")
        self.assertEqual(rules["Slot length"]["value"], "30 minutes")
        self.assertEqual(rules["Auto-confirm new bookings"]["value"], "Off (owner approves each)")
        self.assertEqual(rules["Reminders"]["value"], "On")
        self.assertEqual(rules["Reminder sending window"]["value"], "08:00 to 18:00")
        self.assertEqual(rules["Staff alerts"]["value"], "On")

    def test_reminders_of_another_tenant_do_not_count(self):
        with superuser() as cur:
            cur.execute("insert into public.messaging_automations (tenant_id, kind, enabled) "
                        "values (%s, 'booking_reminder_2h', true)", (T2,))
        self.assertEqual(self.rules()["Reminders"]["value"], "Off")

    def test_escalation_topics_are_shown(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set bot_persona = bot_persona || %s::jsonb "
                        "where tenant_id = %s",
                        (json.dumps({"escalate_topics": "refunds; complaints, medical advice"}), T1))
        self.assertEqual(admin_bookings.get_switch(self.settings, T1)["escalation_topics"],
                         ["refunds", "complaints", "medical advice"])

    def test_the_page_renders_readiness_rules_and_the_dashboard_link(self):
        import time as time_module
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=self.admin, exp=time_module.time() + 600, csrf_token=CSRF)
        tenant = {"id": T1, "name": "Cindy Bakes", "slug": "cindy-bakes", "status": "active"}
        with patch("platform_admin.authz.platform_db.is_platform_admin", return_value=True), \
                patch("platform_admin.routes._tenant", return_value=tenant):
            page = client.get(f"/tenants/{T1}/bookings").get_data(as_text=True)
        for text in ("Readiness", "Booking rules (read-only)", "Cancellation cut-off",
                     f'href="/t/{T1}/bookings/settings"', 'data-readiness="evaluation"',
                     'data-readiness="timezone"', "Escalation topics"):
            self.assertIn(text, page)
        self.assertIn('data-readiness="services" data-ok="yes"', page)
        self.assertIn('data-readiness="evaluation" data-ok="no"', page)
        self.assertNotIn("<script", page.split("Readiness", 1)[1].split("</section>", 1)[0])
