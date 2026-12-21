"""Database-free tests for the tenant-owner bot quality pages (AI Quality policy v1, step 8).

Plan section 6 (decision F) and acceptance tests F8-F13: owners only, request and view are
separate permissions, owners never get partial re-runs, approval, activation or admin links, and
platform-prompt sections are redacted from what owners see. The daily cap itself (F1-F7) is
enforced by the database and tested in tests/test_bq_v1_db.py.
"""

from __future__ import annotations

import contextlib
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import bot_quality_owner as owner_service
from platform_admin.services.validation import ServiceError
from saas.quality import policy
from tests.test_bq_studio_routes import EVAL, TENANT, VERSION, _detail, _v1_detail

OWNER_ID = "0d000000-0000-4000-8000-0000000000a1"
OTHER_EVAL = "0e000000-0000-4000-8000-0000000000ff"
NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
BASE = f"/t/{TENANT}/bot-quality"


def _evaluation(eid, version_id, version_no, outcome, score, *, minutes=0, suite="standard",
                policy_version=policy.POLICY_VERSION, status="completed", role="tenant_owner"):
    stamp = NOW - timedelta(minutes=minutes)
    return {"id": eid, "config_version_id": version_id, "version_no": version_no, "suite": suite,
            "status": status, "score": score, "verdict": None, "policy_version": policy_version,
            "outcome": outcome, "band": "excellent" if score and score >= 90 else None,
            "provisional_score": None, "created_at": stamp, "completed_at": stamp,
            "requested_by_role": role, "failure_kind": None}


V2 = "0b000000-0000-4000-8000-000000000002"
V3 = "0b000000-0000-4000-8000-000000000003"


class OwnerRouteTests(unittest.TestCase):
    role = "owner"

    def setUp(self):
        settings = Settings(secret_key="k" * 40, cookie_secure=False,
                            app_database_url="postgresql://app_backend@db.invalid/postgres",
                            platform_database_url="postgresql://saas_platform_admin@db.invalid/postgres")
        self.app = create_app(settings, bot_provider=Mock())
        self.client = self.app.test_client()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.membership = stack.enter_context(patch(
            "platform_admin.authz.tenant_membership.membership_for",
            side_effect=lambda user, tenant, url=None: {"role": self.role} if tenant == TENANT else None))
        # the service runs for real over a patched store (no database)
        svc = "platform_admin.services.bot_quality_owner."
        stack.enter_context(patch(svc + "_tx", side_effect=lambda *a: contextlib.nullcontext(Mock(_cursor=Mock()))))
        self.versions = [{"id": VERSION, "version_no": 1, "status": "superseded"},
                         {"id": V2, "version_no": 2, "status": "active"},
                         {"id": V3, "version_no": 3, "status": "evaluated"}]
        self.evaluations = [
            _evaluation("0e000000-0000-4000-8000-000000000011", V3, 3, "failed", 97.0, minutes=1),
            _evaluation("0e000000-0000-4000-8000-000000000012", V2, 2, "below_threshold", 80.0, minutes=2),
            _evaluation("0e000000-0000-4000-8000-000000000013", V2, 2, "passed", 95.0, minutes=3),  # older
            _evaluation("0e000000-0000-4000-8000-000000000014", VERSION, 1, "passed", 91.0, minutes=4),
            _evaluation("0e000000-0000-4000-8000-000000000015", VERSION, 1, "passed", 99.0, minutes=5,
                        suite="rerun"),
            _evaluation("0e000000-0000-4000-8000-000000000016", VERSION, 1, None, 99.0, minutes=6,
                        policy_version=None, role="platform_admin"),
        ]
        store = svc + "_store."
        stack.enter_context(patch(store + "list_versions", side_effect=lambda cur: self.versions))
        stack.enter_context(patch(store + "list_evaluations", side_effect=lambda cur, limit=50: self.evaluations))
        self.latest = stack.enter_context(patch(store + "latest_full_evaluations",
                                                side_effect=lambda cur, pv: self.evaluations))
        stack.enter_context(patch(store + "critical_rule_states", return_value=[
            {"rule_key": "security.fake_tool_result", "kind": "mandatory", "enabled": True,
             "updated_by": None, "updated_at": None},
            {"rule_key": "handover.custom_order", "kind": "optional", "enabled": True,
             "updated_by": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "updated_at": NOW}]))
        self.usage = stack.enter_context(patch(store + "owner_cap_status", return_value={
            "cap": 3, "used": 1, "remaining": 2, "timezone": "Africa/Nairobi"}))
        self.enqueue = stack.enter_context(patch(store + "enqueue_evaluation", return_value=EVAL))
        self.detail = stack.enter_context(patch(
            "platform_admin.services.bot_studio.evaluation_detail", return_value=_v1_detail()))
        self.compare = stack.enter_context(patch("platform_admin.services.bot_studio.compare", return_value={
            "before": {"id": EVAL, "version_no": 1, "created_at": NOW},
            "after": {"id": OTHER_EVAL, "version_no": 2, "created_at": NOW},
            "score_before": 90.0, "score_after": 95.0, "score_delta": 5.0, "verdict_before": "ready",
            "verdict_after": "ready", "categories": {}, "labels": {}, "newly_failing": [], "returned": [],
            "resolved": [], "still_failing": [], "new_scenarios": []}))
        self.login()

    def login(self):
        with self.client.session_transaction() as session:
            session.update(t_user_id=OWNER_ID, t_email="owner@example.com", t_exp=time.time() + 600,
                           csrf_token="test-csrf")

    def post(self, path, data=None):
        return self.client.post(path, data={"csrf_token": "test-csrf", **(data or {})})

    # -- T1061: the bot quality pages are admin-only (business_scope) -------------------------
    ROUTES = (("get", ""), ("post", "/evaluate"), ("get", f"/evaluations/{EVAL}"),
              ("get", "/compare"))

    def test_every_quality_route_redirects_a_business_user_to_insights(self):
        for method, suffix in self.ROUTES:
            response = (self.post if method == "post" else self.client.get)(BASE + suffix)
            self.assertEqual(response.status_code, 303, (method, suffix))
            self.assertTrue(response.headers["Location"].endswith(f"/t/{TENANT}/"), (method, suffix))
        self.enqueue.assert_not_called()
        self.detail.assert_not_called()
        self.compare.assert_not_called()

    def test_the_redirect_reveals_nothing_about_another_tenants_evaluation(self):
        response = self.client.get(f"/t/{TENANT}/bot-quality/evaluations/{OTHER_EVAL}")
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(OTHER_EVAL, response.get_data(as_text=True))

    def test_no_nav_link_to_bot_studio_for_a_business_user(self):
        with patch("platform_admin.routes.tenant_dashboard.tenants_service.get_profile",
                   return_value={"tenant": {"name": "Parts Co"}, "settings": {}}), \
                patch("platform_admin.routes.tenant_dashboard.catalogue_service.list_catalogue",
                      return_value=[]):
            page = self.client.get(f"/t/{TENANT}/catalogue").get_data(as_text=True)
        self.assertNotIn("bot-quality", page)
        self.assertNotIn("Bot Studio", page)


class StaffRouteTests(OwnerRouteTests):
    role = "staff"


class RedactionTests(unittest.TestCase):
    def test_marker_line_and_its_paragraph_are_removed(self):
        text = "Hello\nRELEVANT APPROVED KNOWLEDGE\n- fact one\n- fact two\n\nBye"
        self.assertEqual(owner_service.redact_text(text), "Hello\n[platform instructions removed]\n\nBye")

    def test_case_insensitive_and_nested(self):
        data = {"a": ["ground answers only from data"], "b": ("pricing rules: x",), "n": 5, "c": None}
        out = owner_service.redact(data)
        self.assertEqual(out["a"], ["[platform instructions removed]"])
        self.assertEqual(out["b"], ("[platform instructions removed]",))
        self.assertEqual((out["n"], out["c"]), (5, None))

    def test_clean_text_unchanged(self):
        self.assertEqual(owner_service.redact_text("Our cakes cost KSh 1,200."), "Our cakes cost KSh 1,200.")


if __name__ == "__main__":
    unittest.main()
