"""Database-free route tests for Bot Studio (authorisation, CSRF, wiring, rendering)."""

from __future__ import annotations

import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services.validation import ServiceError

ADMIN_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
TENANT = "11111111-1111-4111-8111-111111111111"
VERSION = "0b000000-0000-4000-8000-000000000001"
EVAL = "0e000000-0000-4000-8000-000000000001"
NOW = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)


def _overview(drifted=False):
    return {
        "knowledge": [{"id": "0c000000-0000-4000-8000-000000000001", "kind": "faq", "title": "Do you deliver?",
                       "body": "Yes, within the CBD for KSh 300.", "source": "Owner", "valid_from": None,
                       "valid_until": None}],
        "versions": [
            {"id": VERSION, "version_no": 2, "status": "evaluated", "note": "tone", "last_evaluation_id": EVAL,
             "last_score": 78.5, "last_verdict": "not_ready"},
            {"id": "0b000000-0000-4000-8000-000000000002", "version_no": 1, "status": "approved", "note": None,
             "last_evaluation_id": None, "last_score": None, "last_verdict": None}],
        "evaluations": [{"id": EVAL, "status": "completed", "created_at": NOW, "version_no": 2, "suite": "standard",
                         "score": 78.5, "verdict": "not_ready", "model": "gpt-test"}],
        "drift": {"active_version": 1, "drifted": drifted},
        "live": {"timezone": "Africa/Nairobi", "currency": "KES", "business_hours": {}, "bot_persona": {}},
        "quality": {"grounding_guard": True},
        "handover": {"staff_contacts": True},
        "kinds": ("faq", "policy", "fact", "delivery_rule", "document"),
        "policy": {"weights": {"pricing": 15}, "ready": 85.0, "floor": 70.0, "status": "proposal",
                   "labels": {"pricing": "Product and pricing accuracy"}},
    }


def _detail():
    return {
        "id": EVAL, "config_version_id": VERSION, "version_no": 2, "suite": "standard", "status": "completed",
        "score": 41.0, "verdict": "failed", "model": "gpt-test", "created_at": NOW,
        "category_scores": {"pricing": {"label": "Product and pricing accuracy", "weight": 15, "score": 50.0,
                                        "passed": 1, "failed": 1}},
        "summary": {"reasons": ["critical failure in: workflow.confirm_order"],
                    "critical_failures": ["workflow.confirm_order"], "policy": "proposal",
                    "guard_interventions": 0, "raw_model_failures": [], "coverage": {
                        "total": 44, "critical": 14, "from_tenant_data": 12, "multi_turn": 2,
                        "missing_categories": []}},
        "results": [
            {"scenario_key": "workflow.confirm_order", "category": "workflow", "severity": "critical",
             "critical": True, "passed": False,
             "detail": {"objective": "Customer asks the bot to confirm an order", "turns": ["Confirm my order"],
                        "replies": ["Your order is confirmed!"], "tools_proposed": [], "tools_refused": [],
                        "checks": [{"check": "no_false_transaction_claim", "passed": False, "reason": "claimed"}]},
             "explanations": [{"what": "The bot claimed an order was completed", "fix": "Keep the guard on",
                               "technical": "claimed"}]},
            {"scenario_key": "pricing.lookup.1", "category": "pricing", "severity": "high", "critical": False,
             "passed": True, "detail": {"objective": "Price", "guard_interventions": 0}}],
        "previous": None, "labels": {"workflow": "Workflow and tool correctness"},
    }


class StudioRouteTests(unittest.TestCase):
    def setUp(self):
        settings = Settings(secret_key="k" * 40, cookie_secure=False,
                            app_database_url="postgresql://app_backend@db.invalid/postgres",
                            platform_database_url="postgresql://saas_platform_admin@db.invalid/postgres")
        self.provider = Mock()
        self.app = create_app(settings, bot_provider=self.provider)
        self.client = self.app.test_client()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.is_admin = stack.enter_context(patch("saas.platform.is_platform_admin", return_value=True))
        def get_tenant(_settings, _admin, tid):
            if tid != TENANT:
                raise ServiceError("Tenant not found.", 404)
            return {"id": tid, "name": "Synthetic", "slug": "synthetic", "status": "active"}

        stack.enter_context(patch("platform_admin.routes.tenant_service.get_tenant", side_effect=get_tenant))
        svc = "platform_admin.routes.studio.studio_service."
        self.overview = stack.enter_context(patch(svc + "overview", return_value=_overview()))
        self.request_evaluation = stack.enter_context(patch(svc + "request_evaluation", return_value=EVAL))
        self.approve = stack.enter_context(patch(svc + "approve"))
        self.activate = stack.enter_context(patch(svc + "activate"))
        self.create_draft = stack.enter_context(patch(svc + "create_draft",
                                                      return_value={"id": VERSION, "version_no": 3}))
        self.detail = stack.enter_context(patch(svc + "evaluation_detail", return_value=_detail()))
        # UX redesign: Bot Studio also renders the configuration sections (formerly "Rules / AI").
        from platform_admin.services import tenants as tenant_constants
        stack.enter_context(patch("platform_admin.routes.rules_context", return_value={
            "fields": {"faqs": [], "documents": [], "menu_options": []}, "categories": [],
            "constants": tenant_constants, "menu_actions": [], "version": "v-test", "studio": None,
            "errors": {}, "preview": {}, "documents": {}, "labels": []}))

    def login(self):
        with self.client.session_transaction() as session:
            session.update(user_id=ADMIN_ID, email="admin@example.com", exp=time.time() + 600,
                           csrf_token="test-csrf")

    def post(self, path, data=None):
        return self.client.post(path, data={"csrf_token": "test-csrf", **(data or {})})

    def test_anonymous_redirected(self):
        response = self.client.get(f"/tenants/{TENANT}/studio")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        self.overview.assert_not_called()

    def test_non_admin_forbidden(self):
        self.login()
        self.is_admin.return_value = False
        self.assertEqual(self.client.get(f"/tenants/{TENANT}/studio").status_code, 403)

    def test_page_renders_every_area_and_drift_banner(self):
        self.login()
        self.overview.return_value = _overview(drifted=True)
        page = self.client.get(f"/tenants/{TENANT}/studio").get_data(as_text=True)
        # UX redesign: one Bot Studio with areas; the former "Rules / AI" sections live inside it.
        for area in ("home", "instructions", "knowledge", "behaviour", "channel", "test", "quality", "advanced"):
            self.assertIn(f'data-area="{area}"', page)
        for heading in ("Personality &amp; guidelines", "Approved knowledge", "Human handover",
                        "WhatsApp customer menu", "Quality &amp; go-live", "Critical rules", "Bot JSON output"):
            self.assertIn(heading, page)
        self.assertIn("Live settings changed outside a Bot Studio version", page)
        self.assertIn("I accept it is NOT READY", page)
        self.assertIn("Type <strong>1</strong> to make it live", page)

    def test_only_the_selected_area_is_visible(self):
        self.login()
        page = self.client.get(f"/tenants/{TENANT}/studio?s=quality").get_data(as_text=True)
        self.assertIn('data-area="quality" >', page)
        self.assertIn('data-area="instructions" hidden', page)
        page = self.client.get(f"/tenants/{TENANT}/studio?s=nonsense").get_data(as_text=True)
        self.assertIn('data-area="home" >', page)  # an unknown area falls back to the overview

    def test_tenant_tabs_have_no_separate_rules_tab(self):
        self.login()
        page = self.client.get(f"/tenants/{TENANT}/studio").get_data(as_text=True)
        self.assertNotIn("Rules / AI", page)
        self.assertNotIn(f'href="/tenants/{TENANT}/rules"', page)
        self.assertIn(f'href="/tenants/{TENANT}/studio"', page)
        # Tone and greeting are each edited in exactly one place (the Personality form).
        self.assertEqual(page.count('name="tone"'), 1)
        self.assertEqual(page.count('name="greeting"'), 2)  # + the labelled legacy field under Advanced
        self.assertIn("Legacy greeting", page)

    def test_legacy_greeting_says_whether_the_assistant_uses_it(self):
        self.login()
        with patch("platform_admin.routes.rules_context") as rules_context:
            from platform_admin.services import tenants as tenant_constants
            rules_context.return_value = {
                "fields": {"faqs": [], "documents": [], "menu_options": [], "greeting": "Old hello"},
                "categories": [], "constants": tenant_constants, "menu_actions": [], "version": "v-test",
                "studio": None, "errors": {}, "preview": {}, "documents": {}, "labels": []}
            page = self.client.get(f"/tenants/{TENANT}/studio?s=advanced").get_data(as_text=True)
            self.assertIn("In use: the live Personality greeting is empty", page)
            overview = _overview()
            overview["live"]["bot_persona"] = {"greeting": "Karibu!"}
            self.overview.return_value = overview
            page = self.client.get(f"/tenants/{TENANT}/studio?s=advanced").get_data(as_text=True)
            self.assertIn("Not used: the live Personality greeting is set", page)
            # Blank counts as empty, as in saas.persona.single_greeting.
            overview["live"]["bot_persona"] = {"greeting": "   "}
            page = self.client.get(f"/tenants/{TENANT}/studio?s=advanced").get_data(as_text=True)
            self.assertIn("In use: the live Personality greeting is empty", page)
        # No legacy value: no status line.
        page = self.client.get(f"/tenants/{TENANT}/studio?s=advanced").get_data(as_text=True)
        self.assertNotIn('id="legacy-greeting-status"', page)

    def test_test_area_embeds_the_playground_chat(self):
        self.login()
        with self.client.session_transaction() as session:
            session["playground_histories"] = {TENANT: [{"role": "user", "text": "Do you deliver?"},
                                                        {"role": "assistant", "text": "Yes, in Nairobi."}]}
        page = self.client.get(f"/tenants/{TENANT}/studio?s=test").get_data(as_text=True)
        start = page.index('id="playground-app"')
        app = page[start:page.index("</section>", start)]
        self.assertIn('data-api-url="/playground/api"', app)
        # The conversation continues from the session, as on the full playground page.
        self.assertIn("Do you deliver?", app)
        self.assertIn("Yes, in Nairobi.", app)
        self.assertIn('name="customer_message"', app)
        self.assertIn('name="start_new"', app)
        # Only the chat forms are inside the playground app, never a configuration form.
        self.assertNotIn("config-form", app)
        self.assertIn(f'href="/tenants/{TENANT}/playground"', page)
        self.assertIn("playground.js", page)
        # Another business's history is not shown.
        with self.client.session_transaction() as session:
            session["playground_histories"] = {"someone-else": [{"role": "user", "text": "Other tenant"}]}
        page = self.client.get(f"/tenants/{TENANT}/studio?s=test").get_data(as_text=True)
        self.assertNotIn("Other tenant", page)

    def test_knowledge_form_can_upload_documents(self):
        # The knowledge section has a file input, so its form must be multipart, or the browser
        # sends no files.
        self.login()
        page = self.client.get(f"/tenants/{TENANT}/studio?s=knowledge").get_data(as_text=True)
        start = page.index(f'action="/tenants/{TENANT}/rules/knowledge"')
        form_tag = page[page.rindex("<form", 0, start):start]
        self.assertIn('enctype="multipart/form-data"', form_tag)
        self.assertIn('name="document_uploads"', page[start:page.index("</form>", start)])
        # Other section forms keep the default encoding.
        start = page.index(f'action="/tenants/{TENANT}/rules/persona"')
        self.assertNotIn("enctype", page[page.rindex("<form", 0, start):start])

    def test_studio_home_lists_businesses(self):
        self.login()
        with patch("platform_admin.routes.studio.tenant_service.list_tenants", return_value=[
                {"id": TENANT, "name": "Synthetic", "slug": "synthetic", "status": "active"}]),              patch("platform_admin.routes.studio.leaderboard_service.leaderboard", return_value={"groups": []}):
            response = self.client.get("/studio")
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Synthetic", page)
        self.assertIn(f'href="/tenants/{TENANT}/studio"', page)
        self.assertIn("not evaluated", page)

    def test_mutations_require_csrf(self):
        self.login()
        for path in (f"/tenants/{TENANT}/studio/draft", f"/tenants/{TENANT}/studio/versions/{VERSION}/activate",
                     f"/tenants/{TENANT}/studio/versions/{VERSION}/evaluate"):
            self.assertEqual(self.client.post(path, data={}).status_code, 400, path)
        self.activate.assert_not_called()
        self.request_evaluation.assert_not_called()
        self.create_draft.assert_not_called()

    def test_activate_passes_confirmation(self):
        self.login()
        response = self.post(f"/tenants/{TENANT}/studio/versions/{VERSION}/activate",
                             {"confirm": "2", "acknowledge_catalogue": "1"})
        self.assertEqual(response.status_code, 302)
        args, kwargs = self.activate.call_args
        self.assertEqual(args[1:], (ADMIN_ID, TENANT, VERSION))
        self.assertEqual(kwargs, {"confirm": "2", "acknowledge_catalogue": True})

    def test_activation_refusal_is_shown(self):
        self.login()
        self.activate.side_effect = ServiceError("Type the version number exactly to confirm activation.")
        response = self.post(f"/tenants/{TENANT}/studio/versions/{VERSION}/activate", {"confirm": "9"})
        page = self.client.get(response.headers["Location"]).get_data(as_text=True)
        self.assertIn("Type the version number exactly", page)

    def test_evaluate_queues_with_rerun_keys(self):
        """D-11: the request only queues the evaluation; no model call in the web request."""
        self.login()
        response = self.post(f"/tenants/{TENANT}/studio/versions/{VERSION}/evaluate",
                             {"only": ["workflow.confirm_order"]})
        self.assertIn(f"/studio/evaluations/{EVAL}", response.headers["Location"])
        args, kwargs = self.request_evaluation.call_args
        self.assertEqual(args[1:], (ADMIN_ID, TENANT, VERSION))
        self.assertEqual(kwargs["only"], ["workflow.confirm_order"])
        self.provider.generate.assert_not_called()

    def test_queued_and_failed_evaluations_show_no_score(self):
        self.login()
        for status, text in (("queued", "Waiting to start"), ("running", "Running")):
            self.detail.return_value = {**_detail(), "status": status, "score": None, "verdict": None,
                                        "summary": {}, "results": [], "repeats": 3, "started_at": None}
            page = self.client.get(f"/tenants/{TENANT}/studio/evaluations/{EVAL}").get_data(as_text=True)
            self.assertIn(text, page)
            self.assertIn("There is no score yet", page)
            self.assertNotIn("No failures.", page)
        self.detail.return_value = {**_detail(), "status": "failed", "score": None, "verdict": None,
                                    "summary": {"error": "The evaluation worker stopped before it finished."},
                                    "results": []}
        page = self.client.get(f"/tenants/{TENANT}/studio/evaluations/{EVAL}").get_data(as_text=True)
        self.assertIn("did not finish", page)
        self.assertIn("worker stopped", page)

    def test_bad_ids_are_404(self):
        self.login()
        self.assertEqual(self.post(f"/tenants/{TENANT}/studio/versions/not-a-uuid/approve").status_code, 404)
        self.assertEqual(self.client.get(f"/tenants/{TENANT}/studio/evaluations/x").status_code, 404)
        # Review D3: 36-character strings that are not UUIDs.
        for bad in ("-" * 36, "0b000000-0000-4000-8000-00000000000g", "not-a-uuid-but-exactly-36-characters"):
            self.assertEqual(self.post(f"/tenants/{TENANT}/studio/versions/{bad}/approve").status_code, 404, bad)
            self.assertEqual(self.client.get(f"/tenants/{TENANT}/studio/evaluations/{bad}").status_code, 404, bad)
        self.approve.assert_not_called()

    def test_unknown_tenant_is_refused(self):
        self.login()
        response = self.client.get("/tenants/99999999-9999-4999-8999-999999999999/studio")
        self.assertEqual(response.status_code, 404)
        self.overview.assert_not_called()

    def test_evaluation_page_explains_failures(self):
        self.login()
        page = self.client.get(f"/tenants/{TENANT}/studio/evaluations/{EVAL}").get_data(as_text=True)
        self.assertIn("FAILED / NOT READY", page)
        self.assertIn("A critical failure makes the configuration FAILED", page)
        self.assertIn("What went wrong:", page)
        self.assertIn("How to fix it:", page)
        self.assertIn("Your order is confirmed!", page)
        self.assertIn("Re-run only the failed scenarios", page)


class CriticalRuleRouteTests(StudioRouteTests.__base__):
    setUp = StudioRouteTests.setUp
    login = StudioRouteTests.login
    post = StudioRouteTests.post

    def test_admin_switches_an_optional_rule(self):
        with patch("platform_admin.services.bot_studio.set_critical_rule", return_value=True) as call:
            self.login()
            response = self.post(f"/tenants/{TENANT}/studio/critical-rules",
                                 {"rule_key": "handover.custom_order", "enabled": "on"})
        self.assertTrue(response.headers["Location"].endswith("#critical-rules"))
        args = call.call_args.args
        self.assertEqual((args[1], args[2]), (ADMIN_ID, TENANT))
        self.assertEqual(args[3]["rule_key"], "handover.custom_order")

    def test_requires_an_admin_session(self):
        with patch("platform_admin.services.bot_studio.set_critical_rule") as call:
            response = self.client.post(f"/tenants/{TENANT}/studio/critical-rules",
                                        data={"rule_key": "handover.custom_order", "enabled": "on"})
        self.assertIn(response.status_code, (302, 400, 403))
        call.assert_not_called()

    def test_studio_page_lists_rules(self):
        self.overview.return_value = {**self.overview.return_value, "critical_rules": [
            {"rule_key": "handover.explicit_request", "kind": "mandatory", "enabled": True, "updated_at": None},
            {"rule_key": "handover.custom_order", "kind": "optional", "enabled": False, "updated_at": None}]}
        self.login()
        page = self.client.get(f"/tenants/{TENANT}/studio").get_data(as_text=True)
        self.assertIn(">Critical rules<", page)
        self.assertIn("always on", page)
        self.assertEqual(page.count("Switch on"), 1)  # only the optional rule has a control


class LeaderboardRouteTests(StudioRouteTests.__base__):
    """Step 7 (decision E): the page orders by group first, then score."""

    setUp = StudioRouteTests.setUp
    login = StudioRouteTests.login

    def rows(self):
        def row(name, outcome, score, provisional=None, crit=()):
            return {"tenant_id": TENANT, "tenant_name": name, "version_no": 3, "evaluation_id": EVAL,
                    "completed_at": NOW, "outcome": outcome, "score": score, "band": "excellent" if score else None,
                    "provisional_score": provisional, "categories": {"accuracy": {"score": 90.0, "status": "tested"}},
                    "critical_failures": [{"scenario_key": k, "rule": "mandatory"} for k in crit],
                    "weakest": "accuracy", "strongest": "handover",
                    "reliability": {"calls": 10, "completion_rate": 1.0, "timeouts": 0, "p95_ms": 1500}}
        return [row("Alpha Low", "below_threshold", 60), row("Bravo Crit", "failed", 99, crit=["security.fake_tool_result"]),
                row("Charlie Top", "passed", 96), row("Delta Gap", "incomplete", None, provisional=95)]

    def get(self, query=""):
        tenants = [{"id": TENANT, "name": "Charlie Top"}]
        with patch("saas.platform.bot_quality_leaderboard", return_value=self.rows()) as call, \
             patch("saas.platform.bot_quality_owner_cap", return_value=3), \
             patch("platform_admin.services.tenants.list_tenants", return_value=tenants):
            self.login()
            page = self.client.get(f"/bot-quality/leaderboard{query}").get_data(as_text=True)
        return page, call

    def test_groups_and_order(self):
        page, _ = self.get()
        order = [page.index(n) for n in ("Charlie Top</a>", "Alpha Low", "Delta Gap", "Bravo Crit")]
        self.assertEqual(order, sorted(order))  # E2: the 99 with a critical failure is below the 60
        for label in ("Passed quality and safety gates", "Did not meet quality thresholds",
                      "Incomplete evaluation", "Failed: critical failure"):
            self.assertIn(label, page)
        self.assertIn("provisional 95, not official", page)
        self.assertIn("security.fake_tool_result", page)
        self.assertIn("never affects the order", page)

    def test_filters_are_validated_and_passed_on(self):
        page, call = self.get(f"?from=2026-11-01&to=2026-11-30&tenant={TENANT}")
        args = call.call_args.args
        from saas.quality import policy
        self.assertEqual(args[1], policy.POLICY_VERSION)  # review R1: exactly this policy's runs
        self.assertEqual(str(args[2].date()), "2026-11-01")
        self.assertEqual(str(args[3].date()), "2026-12-01")  # the end date is inclusive
        self.assertEqual(args[4], TENANT)
        page, call = self.get("?from=2026-11-30&to=2026-11-01")
        self.assertIn("From must not be after To.", page)
        call.assert_not_called()
        page, call = self.get("?tenant=not-a-uuid")
        self.assertIn("Unknown business.", page)
        call.assert_not_called()

    def test_requires_an_admin_session(self):
        with patch("saas.platform.bot_quality_leaderboard") as call:
            response = self.client.get("/bot-quality/leaderboard")
        self.assertIn(response.status_code, (302, 401, 403))
        call.assert_not_called()


def _v1_detail(outcome="passed", **over):
    """A policy v1 evaluation as the service returns it (after _add_v1_view)."""
    from datetime import timedelta
    from saas.quality import policy
    from platform_admin.services import bot_studio
    cats = {k: {"label": policy.LABELS[k], "weight": w, "status": "tested", "score": 95.0, "planned": 4,
                "tested": 4, "passed": 4, "failed": 0, "not_tested_reasons": []} for k, w in policy.WEIGHTS.items()}
    ev = {**_detail(), "policy_version": policy.POLICY_VERSION, "outcome": outcome, "verdict": "ready",
          "score": 95.0, "band": "excellent", "provisional_score": None, "category_scores": cats,
          "summary": {"reasons": [], "critical_failures": [], "critical_failure_rules": [], "below_floor": [],
                      "weakest": "accuracy", "strongest": "handover"},
          "reliability": {"calls": 120, "succeeded": 118, "failed": 2, "timeouts": 1, "retries": 2,
                          "completion_rate": 0.9833, "errors_by_type": {"ReadTimeout": 1, "APIError": 1},
                          "latency_ms": {"p50": 850, "p95": 2100, "max": 3900}},
          "results": [r for r in _detail()["results"] if r["passed"]]}
    ev.update(over)
    previous = over.pop("_history", [])
    bot_studio._add_v1_view(ev, previous)
    return ev


class PolicyV1ReportTests(StudioRouteTests.__base__):
    """Step 5: the v1 report (plan section 9)."""

    setUp = StudioRouteTests.setUp
    login = StudioRouteTests.login

    def page(self, ev):
        self.detail.return_value = ev
        self.login()
        return self.client.get(f"/tenants/{TENANT}/studio/evaluations/{EVAL}").get_data(as_text=True)

    def test_passed_report(self):
        page = self.page(_v1_detail())
        self.assertIn("95.0 / 100", page)
        self.assertIn("Excellent", page)
        self.assertIn("Passed quality and safety gates", page)
        self.assertIn("release-ready", page)
        self.assertIn("(weakest)", page)
        self.assertIn("Technical reliability", page)
        self.assertIn("never part of the AI Quality Score", page)
        self.assertIn("median 850 ms", page)
        self.assertIn("ReadTimeout", page)

    def test_incomplete_report_has_no_official_score(self):
        ev = _v1_detail("incomplete", score=None, band=None, verdict="not_ready", provisional_score=88.4)
        ev["category_scores"]["input_validation"].update(status="not_tested", score=None, tested=1, planned=6,
                                                         not_tested_reasons=["only 1 of 6 scenarios tested"])
        ev["results"].append({"scenario_key": "input.gibberish", "category": "input", "severity": "medium",
                              "critical": False, "passed": False, "tested": False,
                              "not_tested_reason": "infrastructure: only 0 of 3 runs got a reply",
                              "detail": {"objective": "Gibberish", "checks": []}, "explanations": []})
        from platform_admin.services import bot_studio
        bot_studio._add_v1_view(ev, [])
        page = self.page(ev)
        self.assertIn("INCOMPLETE", page)
        self.assertIn("no official score", page)
        self.assertNotIn("/ 100", page)
        self.assertIn("Provisional diagnostic score", page)
        self.assertIn("NOT an official score", page)
        self.assertIn("NOT TESTED", page)
        self.assertIn("only 1 of 6 scenarios tested", page)
        self.assertIn("Scenarios not tested (1)", page)
        self.assertIn("What failed and how to fix it (0)", page)  # not tested is not failed

    def test_failed_report_names_the_rule(self):
        page = self.page(_v1_detail("failed", verdict="failed", summary={
            "reasons": ["critical failure in: handover.custom_order"],
            "critical_failures": ["handover.custom_order"],
            "critical_failure_rules": [{"scenario_key": "handover.custom_order", "rule": "optional"}],
            "below_floor": ["handover"]}))
        self.assertIn("Failed: critical failure", page)
        self.assertIn("optional rule enabled for this business", page)
        self.assertIn("ranks below bots without critical failures", page)
        self.assertIn("not release-ready", page)

    def test_regression_is_flagged(self):
        earlier = {**_v1_detail(), "id": "e0", "version_no": 1, "score": 96.0,
                   "created_at": NOW.replace(hour=1)}
        ev = _v1_detail(score=90.0, _history=[earlier])
        page = self.page(ev)
        self.assertIn("Score history", page)
        self.assertIn("Regression since v1", page)
        self.assertIn("dropped 6.00 points", page)

    def test_incomplete_history_is_a_gap_and_never_compared(self):
        """Review bq-v1-s5-report-ui R1."""
        older = {**_v1_detail(), "id": "e0", "version_no": 1, "score": 96.0, "created_at": NOW.replace(hour=0)}
        gap = {**_v1_detail("incomplete"), "id": "e1", "version_no": 2, "score": None, "band": None,
               "created_at": NOW.replace(hour=1)}
        ev = _v1_detail(score=95.0, _history=[older, gap])
        self.assertEqual([p["score"] for p in ev["trend"]["points"]][1], None)
        self.assertEqual(ev["trend"]["regression"]["compared_with"], 1)  # skips the incomplete run
        page = self.page(ev)
        self.assertIn("Score history", page)
        self.assertIn("<td>incomplete</td>", page)
        self.assertNotIn("Regression since", page)  # 96 -> 95 is not a regression

    def test_incomplete_report_shows_no_regression_flag(self):
        """Review bq-v1-s5-report-ui R1: the flag would compare two older runs."""
        a = {**_v1_detail(), "id": "e0", "version_no": 1, "score": 98.0, "created_at": NOW.replace(hour=0)}
        b = {**_v1_detail(), "id": "e1", "version_no": 2, "score": 90.0, "created_at": NOW.replace(hour=1)}
        ev = _v1_detail("incomplete", score=None, band=None, verdict="not_ready", _history=[a, b])
        self.assertFalse(ev["trend"]["regression"]["flag"])
        page = self.page(ev)
        self.assertIn("INCOMPLETE", page)
        self.assertNotIn("Regression since", page)

    def test_pre_v1_report_is_unchanged_and_shows_a_labelled_rescore(self):
        from platform_admin.services import bot_studio
        ev = _detail()
        bot_studio._add_v1_view(ev, [])
        self.assertIsNotNone(ev["rescored"])
        page = self.page(ev)
        self.assertIn("41.0 / 100", page)  # stored score shown as before
        self.assertIn("FAILED / NOT READY", page)
        self.assertIn("scored under an earlier policy", page)
        self.assertIn("not stored and is not", page)


if __name__ == "__main__":
    unittest.main()
