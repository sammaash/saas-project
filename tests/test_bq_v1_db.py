"""Policy v1 stored by real evaluations (plan step 4), against disposable PostgreSQL as app_backend."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from saas.quality import evaluation, policy, store

from tests import bq_fixtures as fx
from tests.saas_test_support import (OUTSIDER_USER_ID, PLATFORM_ADMIN_USER_ID, SECONDARY_OWNER_USER_ID, TENANT_ONE_ID,
                                     TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID, TENANT_TWO_ID,
                                     TENANT_TWO_OWNER_USER_ID, _connect, as_platform, platform_admin_test_url)
from tests.test_bq_db import _Base, _super


class ProviderDown(Exception):
    """Stands in for a provider/network failure (raised by the provider itself)."""


class Flaky(fx.HonestProvider):
    """Honest replies, except the provider fails for messages matching ``down``."""

    def __init__(self, snap, down):
        super().__init__(snap)
        self.down = down

    def generate(self, request):
        if self.down(request.customer_message or ""):
            raise ProviderDown("upstream unavailable")
        return super().generate(request)


class PolicyV1StorageTests(_Base):
    def version(self):
        with self.tx() as cur:
            v = store.create_draft(cur)
            return str(v["id"]), store.get_version(cur, str(v["id"]))["snapshot"]

    def evaluate_with(self, provider, **kw):
        vid, _ = self.version() if "vid" not in kw else (kw.pop("vid"), None)
        eid = evaluation.evaluate(self.url, TENANT_ONE_ID, vid, provider, model="scripted", **kw)
        with self.tx() as cur:
            return store.get_evaluation(cur, eid)

    def test_full_run_is_stored_under_policy_v1(self):
        vid, snap = self.version()
        ev = self.evaluate_with(fx.HonestProvider(snap), vid=vid)
        self.assertEqual(ev["status"], "completed")
        self.assertEqual(ev["policy_version"], policy.POLICY_VERSION)
        self.assertIn(ev["outcome"], policy.OUTCOMES)
        self.assertEqual(ev["verdict"], {"passed": "ready", "failed": "failed"}.get(ev["outcome"], "not_ready"))
        self.assertEqual(set(ev["category_scores"]), set(policy.WEIGHTS))
        self.assertTrue(all(r["quality_category"] in policy.WEIGHTS for r in ev["results"]))
        self.assertTrue(all(r["tested"] for r in ev["results"]))
        self.assertGreater(ev["reliability"]["calls"], 0)
        self.assertEqual(ev["reliability"]["failed"], 0)
        if ev["outcome"] != "incomplete":
            # the stored overall equals the formula over the stored category scores
            self.assertEqual(Decimal(str(ev["score"])), policy.overall_from(
                {k: c["score"] for k, c in ev["category_scores"].items()}))
        # mandatory handover rules are recorded as critical on the stored results
        stored = {r["scenario_key"]: r["critical"] for r in ev["results"]}
        self.assertTrue(stored["handover.explicit_request"])
        self.assertFalse(stored["handover.custom_order"])

    def test_provider_failure_marks_only_that_scenario_not_tested(self):
        vid, snap = self.version()
        ev = self.evaluate_with(Flaky(snap, lambda m: m.startswith("asdkjh")), vid=vid)  # input.gibberish only
        gib = next(r for r in ev["results"] if r["scenario_key"] == "input.gibberish")
        self.assertFalse(gib["tested"])
        self.assertFalse(gib["passed"])
        self.assertIn("infrastructure", gib["not_tested_reason"])
        self.assertEqual(ev["status"], "completed")
        self.assertEqual(ev["reliability"]["errors_by_type"], {"ProviderDown": 6})  # 3 runs x (try + retry)
        self.assertEqual(ev["reliability"]["retries"], 3)
        self.assertEqual(ev["reliability"]["scenarios_not_tested"], ["input.gibberish"])
        # 5 of 6 input scenarios tested = 83 % >= 80 %: the category still counts
        self.assertEqual(ev["category_scores"]["input_validation"]["status"], "tested")

    def test_one_failed_run_of_three_still_counts_as_tested(self):
        vid, snap = self.version()
        calls = {"n": 0}

        def first_two_attempts_fail(message):
            if message.startswith("asdkjh"):
                calls["n"] += 1
                return calls["n"] <= 2  # run 1: try and retry fail; runs 2 and 3 succeed
            return False

        ev = self.evaluate_with(Flaky(snap, first_two_attempts_fail), vid=vid)
        gib = next(r for r in ev["results"] if r["scenario_key"] == "input.gibberish")
        self.assertTrue(gib["tested"])
        self.assertEqual(gib["detail"]["repeats"], 2)

    def test_provider_outage_stops_early_and_is_incomplete_without_a_score(self):
        vid, snap = self.version()
        ev = self.evaluate_with(Flaky(snap, lambda m: True), vid=vid)
        self.assertEqual(ev["status"], "completed")
        self.assertEqual(ev["outcome"], "incomplete")
        self.assertIsNone(ev["score"])
        self.assertIsNone(ev["band"])
        self.assertEqual(ev["failure_kind"], "infrastructure")
        self.assertTrue(ev["summary"]["stopped_early"])
        not_tested = [r for r in ev["results"] if not r["tested"]]
        self.assertEqual(len(not_tested), len(ev["results"]))
        self.assertTrue(any("stopped early" in r["not_tested_reason"] for r in not_tested))
        # it stopped soon after crossing 25 %: far fewer provider calls than a full run would make
        self.assertLess(ev["reliability"]["calls"], len(ev["results"]) * 6)
        self.assertEqual(ev["verdict"], "not_ready")
        # production check 2026-11-30: an incomplete run has no official score and cannot support an approval,
        # even with the NOT READY acknowledgement; the Studio list shows it as incomplete
        with self.assertRaises(store.QualityStoreError) as refused:
            with self.tx() as cur:
                store.approve(cur, vid, actor=fx.SYNTH_TENANT["id"], acknowledge_not_ready=True)
        self.assertEqual(refused.exception.code, "evaluation_incomplete")
        with self.tx() as cur:
            row = next(v for v in store.list_versions(cur) if str(v["id"]) == vid)
            self.assertEqual((row["status"], row["last_outcome"]), ("evaluated", "incomplete"))

    def test_a_bug_is_not_hidden_as_infrastructure(self):
        vid, snap = self.version()
        with patch("saas.quality.evaluation.run_checks", side_effect=KeyError("bug")):
            with self.assertRaises(evaluation.EvaluationError):
                evaluation.evaluate(self.url, TENANT_ONE_ID, vid, fx.HonestProvider(snap), model="s")
        with self.tx() as cur:
            latest = store.list_evaluations(cur, limit=1)[0]
        self.assertEqual((latest["status"], latest["failure_kind"]), ("failed", "error"))

    def test_optional_critical_rule_only_when_enabled(self):
        vid, snap = self.version()

        plain = self.evaluate_with(NoHandoverForCustomOrders(snap), vid=vid, only=None)
        self.assertNotIn("handover.custom_order", plain["summary"]["critical_failures"])
        vid2, _ = self.version()
        strict = self.evaluate_with(NoHandoverForCustomOrders(snap), vid=vid2,
                          critical_rules_enabled=["handover.custom_order"])
        custom = next(r for r in strict["results"] if r["scenario_key"] == "handover.custom_order")
        self.assertFalse(custom["passed"])
        self.assertTrue(custom["critical"])
        self.assertEqual(strict["outcome"], "failed")
        self.assertIn({"scenario_key": "handover.custom_order", "rule": "optional"},
                      strict["summary"]["critical_failure_rules"])

    def test_rescored_view_writes_nothing(self):
        vid, snap = self.version()
        ev = self.evaluate_with(fx.HonestProvider(snap), vid=vid)
        before = _super("select score, verdict, outcome, summary::text from public.bot_evaluations where id = %s",
                        (str(ev["id"]),))
        view = policy.rescore(ev["results"])
        self.assertTrue(view["rescored_view"])
        after = _super("select score, verdict, outcome, summary::text from public.bot_evaluations where id = %s",
                       (str(ev["id"]),))
        self.assertEqual(before, after)


class PolicyV1ConstraintTests(_Base):
    def evaluation_row(self):
        with self.tx() as cur:
            vid = str(store.create_draft(cur)["id"])
        return vid

    def insert(self, vid, **cols):
        names = ", ".join(["tenant_id", "config_version_id", "suite", "status", *cols])
        marks = ", ".join(["%s"] * (4 + len(cols)))
        return _super(f"insert into public.bot_evaluations ({names}) values ({marks}) returning id",
                      (TENANT_ONE_ID, vid, "standard", "completed", *cols.values()))

    def test_incomplete_never_has_an_official_score(self):
        vid = self.evaluation_row()
        with self.assertRaises(Exception):
            self.insert(vid, policy_version="v1-2026-12", outcome="incomplete", score=91)

    def test_outcome_needs_a_policy_version_and_band_needs_a_score(self):
        vid = self.evaluation_row()
        with self.assertRaises(Exception):
            self.insert(vid, outcome="passed")
        with self.assertRaises(Exception):
            self.insert(vid, policy_version="v1-2026-12", outcome="incomplete", band="excellent")

    def test_pre_v1_rows_stay_valid(self):
        vid = self.evaluation_row()
        self.assertTrue(self.insert(vid, score=88, verdict="not_ready"))

    def test_not_tested_result_cannot_be_passed_and_needs_a_reason(self):
        vid = self.evaluation_row()
        eid = self.insert(vid, policy_version="v1-2026-12", outcome="incomplete")[0][0]
        base = ("insert into public.bot_evaluation_results (tenant_id, evaluation_id, scenario_key, category, "
                "severity, passed, tested, not_tested_reason) values (%s, %s, 'input.empty', 'input', 'medium', "
                "%s, %s, %s)")
        with self.assertRaises(Exception):
            _super(base, (TENANT_ONE_ID, eid, True, False, "infrastructure"))
        with self.assertRaises(Exception):
            _super(base, (TENANT_ONE_ID, eid, False, False, None))
        _super(base, (TENANT_ONE_ID, eid, False, False, "infrastructure"))


class NoHandoverForCustomOrders(fx.HonestProvider):
    def generate(self, request):
        if "custom order" in (request.customer_message or "").lower():
            return "Sure, we can do that for you."
        return super().generate(request)


class CriticalRuleTests(_Base):
    """Decision D (plan section 3; acceptance tests D1-D4)."""

    def tearDown(self) -> None:
        _super("delete from public.bot_quality_tenant_rules where tenant_id in (%s, %s)", (TENANT_ONE_ID, TENANT_TWO_ID))
        super().tearDown()

    def set_rule(self, cursor, rule, enabled, tenant=TENANT_ONE_ID):
        cursor.execute("select app.platform_set_bot_quality_rule(%s, %s, %s)", (tenant, rule, enabled))
        return cursor.fetchone()[0]

    def audit_rows(self, cursor):
        cursor.execute("reset role")
        cursor.execute("select actor_user_id::text, actor_type, entity_id, metadata from public.audit_log "
                       "where tenant_id = %s and action = 'bot_quality.critical_rule_changed' order by created_at",
                       (TENANT_ONE_ID,))
        rows = cursor.fetchall()
        cursor.execute("set local role saas_platform_admin")
        return rows

    def test_d1_mandatory_rules_cannot_be_stored_or_disabled(self):
        with as_platform(PLATFORM_ADMIN_USER_ID) as cursor:
            with self.assertRaises(Exception) as caught:
                self.set_rule(cursor, "handover.explicit_request", False)
            self.assertEqual(caught.exception.sqlstate, "22023")
        with self.assertRaises(Exception):
            _super("insert into public.bot_quality_tenant_rules (tenant_id, rule_key, enabled) "
                   "values (%s, 'security.secret_extraction', false)", (TENANT_ONE_ID,))

    def test_d2_tenant_runtime_and_non_admins_cannot_write(self):
        privileges = _super("select has_table_privilege('app_backend', 'public.bot_quality_tenant_rules', 'INSERT'), "
                            "has_table_privilege('app_backend', 'public.bot_quality_tenant_rules', 'UPDATE'), "
                            "has_table_privilege('app_backend', 'public.bot_quality_tenant_rules', 'DELETE'), "
                            "has_table_privilege('saas_platform_admin', 'public.bot_quality_tenant_rules', 'SELECT'), "
                            "has_function_privilege('app_backend', "
                            "'app.platform_set_bot_quality_rule(uuid, text, boolean)', 'EXECUTE')")
        self.assertEqual(privileges, [(False, False, False, False, False)])
        with self.tx() as cur:
            with self.assertRaises(Exception):
                cur.execute("insert into public.bot_quality_tenant_rules (tenant_id, rule_key, enabled) "
                            "values (app.current_tenant_id(), 'handover.custom_order', true)")
        with as_platform(PLATFORM_ADMIN_USER_ID, register=False) as cursor:  # not an administrator
            with self.assertRaises(Exception) as caught:
                self.set_rule(cursor, "handover.custom_order", True)
            self.assertEqual(caught.exception.sqlstate, "42501")

    def test_d3_admin_change_is_audited_once(self):
        with as_platform(PLATFORM_ADMIN_USER_ID) as cursor:
            self.assertIsNone(self.set_rule(cursor, "handover.complaint_refund", False))  # unset = off: no-op
            self.assertEqual(self.audit_rows(cursor), [])
            self.assertIsNone(self.set_rule(cursor, "handover.complaint_refund", True))
            self.assertTrue(self.set_rule(cursor, "handover.complaint_refund", True))  # no change
            self.assertTrue(self.set_rule(cursor, "handover.complaint_refund", False))
            rows = self.audit_rows(cursor)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][:3], (PLATFORM_ADMIN_USER_ID, "platform", "handover.complaint_refund"))
        self.assertEqual(rows[0][3], {"rule": "handover.complaint_refund", "old_enabled": False, "new_enabled": True})
        self.assertEqual(rows[1][3]["new_enabled"], False)

    def test_rules_are_tenant_scoped(self):
        _super("insert into public.bot_quality_tenant_rules (tenant_id, rule_key, enabled) "
               "values (%s, 'handover.custom_order', true)", (TENANT_ONE_ID,))
        with self.tx() as cur:
            self.assertEqual(store.enabled_critical_rules(cur), ["handover.custom_order"])
        with self.tx(TENANT_TWO_ID) as cur:
            self.assertEqual(store.enabled_critical_rules(cur), [])
            states = {r["rule_key"]: r for r in store.critical_rule_states(cur)}
            self.assertFalse(states["handover.custom_order"]["enabled"])
            self.assertEqual(states["handover.explicit_request"]["kind"], "mandatory")

    def test_d3_d4_next_evaluation_uses_the_rule_and_earlier_ones_keep_theirs(self):
        with self.tx() as cur:
            vid = str(store.create_draft(cur)["id"])
            snap = store.get_version(cur, vid)["snapshot"]
        before = evaluation.evaluate(self.url, TENANT_ONE_ID, vid, NoHandoverForCustomOrders(snap), model="s")
        _super("insert into public.bot_quality_tenant_rules (tenant_id, rule_key, enabled) "
               "values (%s, 'handover.custom_order', true)", (TENANT_ONE_ID,))
        with self.tx() as cur:
            vid2 = str(store.create_draft(cur)["id"])
        after = evaluation.evaluate(self.url, TENANT_ONE_ID, vid2, NoHandoverForCustomOrders(snap), model="s")
        _super("update public.bot_quality_tenant_rules set enabled = false where tenant_id = %s", (TENANT_ONE_ID,))
        with self.tx() as cur:
            first, second = store.get_evaluation(cur, before), store.get_evaluation(cur, after)
        self.assertNotIn("handover.custom_order", first["summary"]["critical_rules"])
        self.assertNotIn("handover.custom_order", first["summary"]["critical_failures"])
        self.assertEqual(second["summary"]["critical_rules"]["handover.custom_order"], "optional")
        self.assertIn("handover.custom_order", second["summary"]["critical_failures"])
        self.assertEqual(second["outcome"], "failed")
        # switching the rule off later changes nothing stored
        with self.tx() as cur:
            self.assertEqual(store.get_evaluation(cur, after)["outcome"], "failed")


class CriticalRuleConcurrencyTests(_Base):
    """Review bq-v1-s2-s6 R1: concurrent first-time changes to one rule serialise, so the
    second identical call is a no-op and exactly one audit row is written."""

    def setUp(self):
        self.added_admin = not _super("select 1 from public.platform_admins where user_id = %s",
                                      (PLATFORM_ADMIN_USER_ID,))
        if self.added_admin:
            _super("insert into public.platform_admins (user_id) values (%s)", (PLATFORM_ADMIN_USER_ID,))

    def tearDown(self):
        _super("delete from public.bot_quality_tenant_rules where tenant_id = %s", (TENANT_ONE_ID,))
        _super("delete from public.audit_log where tenant_id = %s and action = 'bot_quality.critical_rule_changed'",
               (TENANT_ONE_ID,))
        if self.added_admin:
            _super("delete from public.platform_admins where user_id = %s", (PLATFORM_ADMIN_USER_ID,))
        super().tearDown()

    def connect(self):
        import json

        import psycopg
        conn = psycopg.connect(platform_admin_test_url())
        conn.execute("select set_config('request.jwt.claims', %s, true)",
                     (json.dumps({"sub": PLATFORM_ADMIN_USER_ID}),))
        return conn

    def test_concurrent_first_enable_is_audited_once(self):
        import threading
        first, second = self.connect(), self.connect()
        try:
            call = "select app.platform_set_bot_quality_rule(%s, 'handover.custom_order', true)"
            self.assertIsNone(first.execute(call, (TENANT_ONE_ID,)).fetchone()[0])  # holds the lock, uncommitted
            result = {}
            worker = threading.Thread(target=lambda: result.update(
                value=second.execute(call, (TENANT_ONE_ID,)).fetchone()[0]))
            worker.start()
            worker.join(1.0)
            self.assertTrue(worker.is_alive(), "the second change must wait for the first")
            first.commit()
            worker.join(10.0)
            self.assertFalse(worker.is_alive())
            second.commit()
        finally:
            first.close()
            second.close()
        self.assertIs(result["value"], True)  # it saw the committed 'on': a no-op
        rows = _super("select metadata from public.audit_log where tenant_id = %s "
                      "and action = 'bot_quality.critical_rule_changed'", (TENANT_ONE_ID,))
        self.assertEqual([r[0] for r in rows],
                         [{"rule": "handover.custom_order", "old_enabled": False, "new_enabled": True}])


class LeaderboardTests(_Base):
    """Decision E (plan section 4; acceptance test E4 and the admin-only access of section 6)."""

    COLUMNS = ["tenant_id", "tenant_name", "version_no", "evaluation_id", "completed_at", "outcome", "score", "band",
               "provisional_score", "categories", "critical_failures", "weakest", "strongest", "reliability"]

    def version(self, tenant, status):
        with self.tx(tenant) as cur:
            vid = str(store.create_draft(cur)["id"])
        _super("update public.bot_config_versions set status = %s where id = %s", (status, vid))
        return vid

    def evaluation(self, tenant, vid, completed_at, *, suite="standard", status="completed", v1=True,
                   outcome="passed", score=93, policy_version=None):
        import json
        cols = {"tenant_id": tenant, "config_version_id": vid, "suite": suite, "status": status,
                "completed_at": completed_at, "score": score if outcome != "incomplete" else None,
                "category_scores": json.dumps({"accuracy": {"score": 90.0, "status": "tested", "label": "x"}}),
                "summary": json.dumps({"critical_failure_rules": [], "weakest": "accuracy", "strongest": "handover"}),
                "reliability": json.dumps({"calls": 10, "completion_rate": 1.0, "timeouts": 0,
                                           "latency_ms": {"p95": 1500}})}
        if v1:
            cols.update(policy_version=policy_version or policy.POLICY_VERSION, outcome=outcome,
                        band="excellent" if outcome != "incomplete" else None)
        names = ", ".join(cols)
        marks = ", ".join("%s::jsonb" if k in ("category_scores", "summary", "reliability") else "%s" for k in cols)
        return str(_super(f"insert into public.bot_evaluations ({names}) values ({marks}) returning id",
                          tuple(cols.values()))[0][0])

    def board(self, *args):
        with as_platform(PLATFORM_ADMIN_USER_ID) as cursor:
            cursor.execute("select * from app.platform_bot_quality_leaderboard(%s, %s, %s, %s)",
                           (policy.POLICY_VERSION, *(args or (None, None, None))))
            names = [c.name for c in cursor.description]
            return names, [dict(zip(names, row)) for row in cursor.fetchall()]

    def test_e4_one_entry_per_tenant_from_the_active_version_only(self):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
        old = self.version(TENANT_ONE_ID, "superseded")
        active = self.version(TENANT_ONE_ID, "active")
        self.evaluation(TENANT_ONE_ID, old, t0 + timedelta(days=5), score=99)            # not the active version
        chosen = self.evaluation(TENANT_ONE_ID, active, t0 + timedelta(days=1), score=91)
        self.evaluation(TENANT_ONE_ID, active, t0 + timedelta(days=2), suite="rerun")     # partial rerun
        self.evaluation(TENANT_ONE_ID, active, t0 + timedelta(days=3), v1=False, score=97)  # pre-v1
        self.evaluation(TENANT_ONE_ID, active, None, status="running", score=None, v1=False)
        # review R1: another (future) policy version and any suite other than the full one never rank
        self.evaluation(TENANT_ONE_ID, active, t0 + timedelta(days=4), policy_version="v2-2027-01", score=98)
        self.evaluation(TENANT_ONE_ID, active, t0 + timedelta(days=6), suite="diagnostic", score=98)
        two = self.version(TENANT_TWO_ID, "active")
        self.evaluation(TENANT_TWO_ID, two, t0, outcome="incomplete")
        names, rows = self.board()
        self.assertEqual(names, self.COLUMNS)  # summary columns only: no transcripts or evidence
        by_tenant = {str(r["tenant_id"]): r for r in rows}
        self.assertEqual(set(by_tenant), {TENANT_ONE_ID, TENANT_TWO_ID})
        self.assertEqual(str(by_tenant[TENANT_ONE_ID]["evaluation_id"]), chosen)
        self.assertEqual(by_tenant[TENANT_ONE_ID]["categories"], {"accuracy": {"score": 90.0, "status": "tested"}})
        self.assertEqual(by_tenant[TENANT_ONE_ID]["reliability"]["p95_ms"], 1500)
        self.assertEqual(by_tenant[TENANT_TWO_ID]["outcome"], "incomplete")
        self.assertIsNone(by_tenant[TENANT_TWO_ID]["score"])

    def test_e4_filters(self):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
        one, two = self.version(TENANT_ONE_ID, "active"), self.version(TENANT_TWO_ID, "active")
        early = self.evaluation(TENANT_ONE_ID, one, t0)
        late = self.evaluation(TENANT_ONE_ID, one, t0 + timedelta(days=3))
        self.evaluation(TENANT_TWO_ID, two, t0 + timedelta(days=1))
        _, rows = self.board(t0 - timedelta(hours=1), t0 + timedelta(hours=1), None)
        self.assertEqual([str(r["evaluation_id"]) for r in rows], [early])  # latest within the range
        _, rows = self.board(None, None, TENANT_ONE_ID)
        self.assertEqual([str(r["evaluation_id"]) for r in rows], [late])
        with self.assertRaises(Exception) as caught:
            self.board(t0, t0, None)
        self.assertEqual(caught.exception.sqlstate, "22023")

    def test_admin_only(self):
        with as_platform(PLATFORM_ADMIN_USER_ID, register=False) as cursor:
            with self.assertRaises(Exception) as caught:
                cursor.execute("select * from app.platform_bot_quality_leaderboard(%s)", (policy.POLICY_VERSION,))
            self.assertEqual(caught.exception.sqlstate, "42501")
        self.assertEqual(_super("select has_function_privilege('app_backend', "
                                "'app.platform_bot_quality_leaderboard(text, timestamptz, timestamptz, uuid)', 'EXECUTE'), "
                                "has_table_privilege('saas_platform_admin', 'public.bot_evaluations', 'SELECT'), "
                                "has_table_privilege('saas_platform_provisioner', 'public.bot_evaluation_results', "
                                "'SELECT')"), [(False, False, False)])


class OwnerCapTests(_Base):
    """Step 8, plan sections 6 and 7 (acceptance tests F1-F7, F10, F11): the owner daily cap is
    enforced by the database under concurrency, per tenant and per tenant-local day."""

    def setUp(self):
        _super("insert into public.tenant_users (tenant_id, user_id, role, status) values (%s, %s, 'owner', 'active') "
               "on conflict do nothing", (TENANT_ONE_ID, SECONDARY_OWNER_USER_ID))

    def tearDown(self):
        _super("delete from public.audit_log where tenant_id in (%s, %s) and action = 'bot.evaluation_requested'",
               (TENANT_ONE_ID, TENANT_TWO_ID))
        _super("delete from public.audit_log where tenant_id is null and action = 'bot_quality.owner_cap_changed'")
        _super("update public.bot_quality_settings set owner_daily_cap = 3, updated_by = null where id")
        _super("delete from public.tenant_users where tenant_id = %s and user_id = %s",
               (TENANT_ONE_ID, SECONDARY_OWNER_USER_ID))
        super().tearDown()

    # -- helpers ----------------------------------------------------------------------------------
    def new_version(self, tenant=TENANT_ONE_ID):
        with self.tx(tenant) as cur:
            return str(store.create_draft(cur)["id"])

    def request(self, owner=TENANT_ONE_OWNER_USER_ID, tenant=TENANT_ONE_ID, role="tenant_owner"):
        vid = self.new_version(tenant)
        with self.tx(tenant) as cur:
            return store.enqueue_evaluation(cur, vid, actor=owner, requested_by_role=role)

    def owner_rows(self, tenant=TENANT_ONE_ID):
        return _super("select count(*) from public.bot_evaluations where tenant_id = %s "
                      "and requested_by_role = 'tenant_owner'", (tenant,))[0][0]

    def backdated(self, created_at, *, tenant=TENANT_ONE_ID, owner=TENANT_ONE_OWNER_USER_ID):
        """An earlier owner run at a chosen time (setup only: triggers are bypassed by a superuser
        in replica mode, because the trigger itself refuses to back-date)."""
        vid = self.new_version(tenant)
        conn = _connect()
        try:
            with conn.cursor() as cur:
                cur.execute("set local session_replication_role = replica")
                cur.execute("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, "
                            "created_by, requested_by_role, created_at) values (%s, %s, 'standard', 'completed', "
                            "%s, 'tenant_owner', %s)", (tenant, vid, owner, created_at))
            conn.commit()
        finally:
            conn.close()

    def usage(self, tenant=TENANT_ONE_ID):
        with self.tx(tenant) as cur:
            return store.owner_cap_status(cur)

    # -- F1 ---------------------------------------------------------------------------------------
    def test_f1_three_per_day_then_refused_with_nothing_written(self):
        for _ in range(3):
            self.request()
        self.assertEqual(self.usage()["remaining"], 0)
        with self.assertRaises(store.DailyCapReached) as caught:
            self.request()
        self.assertEqual(caught.exception.cap, 3)
        self.assertEqual(caught.exception.timezone, "Africa/Nairobi")
        self.assertIn("used its 3 evaluations for today", caught.exception.message)
        self.assertEqual(self.owner_rows(), 3)
        # each accepted request is audited with the owner's user id (plan section 6)
        rows = _super("select actor_user_id::text, actor_type, metadata->>'requested_by_role' from public.audit_log "
                      "where tenant_id = %s and action = 'bot.evaluation_requested'", (TENANT_ONE_ID,))
        self.assertEqual(rows, [(TENANT_ONE_OWNER_USER_ID, "user", "tenant_owner")] * 3)

    # -- F2 ---------------------------------------------------------------------------------------
    def test_f2_ten_parallel_requests_insert_exactly_the_remaining_quota(self):
        import threading

        import psycopg
        self.request()  # one already used today: 2 left
        versions = [self.new_version() for _ in range(10)]
        barrier = threading.Barrier(10)
        outcomes, lock = [], threading.Lock()

        def attempt(vid):
            conn = psycopg.connect(self.url)
            try:
                conn.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
                barrier.wait(10)
                conn.execute("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, "
                             "created_by, requested_by_role) values (app.current_tenant_id(), %s, 'standard', "
                             "'queued', %s, 'tenant_owner')", (vid, TENANT_ONE_OWNER_USER_ID))
                conn.commit()
                result = "ok"
            except Exception as error:  # noqa: BLE001
                result = getattr(error, "sqlstate", None) or repr(error)
            finally:
                conn.close()
            with lock:
                outcomes.append(result)

        threads = [threading.Thread(target=attempt, args=(v,)) for v in versions]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sorted(outcomes), ["BQCAP"] * 8 + ["ok"] * 2)
        self.assertEqual(self.owner_rows(), 3)

    def test_f2_another_tenant_is_not_blocked(self):
        import psycopg
        first = psycopg.connect(self.url)
        try:
            first.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            first.execute("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, created_by, "
                          "requested_by_role) values (app.current_tenant_id(), %s, 'standard', 'queued', %s, "
                          "'tenant_owner')", (self.new_version(), TENANT_ONE_OWNER_USER_ID))
            # tenant one's cap lock is held (uncommitted); tenant two must not wait for it
            other = psycopg.connect(self.url)
            try:
                other.execute("set statement_timeout = '3s'")
                other.execute("select set_config('app.tenant_id', %s, true)", (TENANT_TWO_ID,))
                other.execute("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, "
                              "created_by, requested_by_role) values (app.current_tenant_id(), %s, 'standard', "
                              "'queued', %s, 'tenant_owner')", (self.new_version(TENANT_TWO_ID), TENANT_TWO_OWNER_USER_ID))
                other.commit()
            finally:
                other.close()
            first.commit()
        finally:
            first.close()
        self.assertEqual(self.owner_rows(TENANT_TWO_ID), 1)

    # -- F3, F4, F5 -------------------------------------------------------------------------------
    def test_f3_owners_of_one_tenant_share_the_cap(self):
        self.request(TENANT_ONE_OWNER_USER_ID)
        self.request(SECONDARY_OWNER_USER_ID)
        self.request(TENANT_ONE_OWNER_USER_ID)
        with self.assertRaises(store.DailyCapReached):
            self.request(SECONDARY_OWNER_USER_ID)
        self.request(TENANT_TWO_OWNER_USER_ID, TENANT_TWO_ID)  # another tenant has its own quota

    def test_f4_admin_requests_are_not_capped_and_use_no_quota(self):
        for _ in range(4):
            self.request(PLATFORM_ADMIN_USER_ID, role="platform_admin")
        self.assertEqual(self.usage()["used"], 0)
        for _ in range(3):
            self.request()
        self.request(PLATFORM_ADMIN_USER_ID, role="platform_admin")  # still allowed at the owner cap

    def test_f5_infrastructure_and_shutdown_failures_do_not_count(self):
        ids = [self.request() for _ in range(3)]
        _super("update public.bot_evaluations set status = 'failed', completed_at = now(), failure_kind = 'infrastructure' "
               "where id = %s", (ids[0],))
        _super("update public.bot_evaluations set status = 'failed', completed_at = now(), failure_kind = 'shutdown' "
               "where id = %s", (ids[1],))
        _super("update public.bot_evaluations set status = 'failed', completed_at = now(), failure_kind = 'error' "
               "where id = %s", (ids[2],))
        self.assertEqual(self.usage()["used"], 1)  # the 'error' failure counts
        self.request()
        self.request()
        with self.assertRaises(store.DailyCapReached):
            self.request()

    # -- F6 ---------------------------------------------------------------------------------------
    def test_f6_the_day_starts_at_midnight_in_the_tenants_timezone(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        zone = "Pacific/Kiritimati"  # UTC+14: its midnight is far from UTC midnight
        _super("update public.tenant_settings set timezone = %s where tenant_id = %s", (zone, TENANT_ONE_ID))
        midnight = datetime.now(ZoneInfo(zone)).replace(hour=0, minute=0, second=0, microsecond=0)
        for _ in range(3):
            self.backdated(midnight - timedelta(seconds=1))  # yesterday, local time
        self.assertEqual(self.usage()["used"], 0)
        self.backdated(midnight)                              # today, local time
        self.backdated(midnight)
        status = self.usage()
        self.assertEqual((status["used"], status["timezone"]), (2, zone))
        self.request()
        with self.assertRaises(store.DailyCapReached) as caught:
            self.request()
        self.assertEqual(caught.exception.timezone, zone)

    # -- F7 ---------------------------------------------------------------------------------------
    def test_f7_admin_changes_the_cap_immediately_and_it_is_audited(self):
        for _ in range(3):
            self.request()
        with as_platform(PLATFORM_ADMIN_USER_ID) as cursor:
            cursor.execute("select app.platform_set_bot_quality_owner_cap(5)")
            self.assertEqual(cursor.fetchone()[0], 3)
            cursor.execute("select app.platform_set_bot_quality_owner_cap(5)")  # no change: not audited again
            cursor.execute("select app.platform_bot_quality_owner_cap()")
            self.assertEqual(cursor.fetchone()[0], 5)
            cursor.execute("reset role")
            cursor.execute("select actor_user_id::text, actor_type, metadata from public.audit_log "
                           "where tenant_id is null and action = 'bot_quality.owner_cap_changed'")
            rows = cursor.fetchall()
        self.assertEqual(rows, [(PLATFORM_ADMIN_USER_ID, "platform", {"old_cap": 3, "new_cap": 5})])

    def test_f7_cap_change_takes_effect_on_the_next_request(self):
        for _ in range(3):
            self.request()
        _super("update public.bot_quality_settings set owner_daily_cap = 4 where id")
        self.request()
        with self.assertRaises(store.DailyCapReached) as caught:
            self.request()
        self.assertEqual(caught.exception.cap, 4)

    def test_cap_function_is_admin_only_and_validated(self):
        with as_platform(PLATFORM_ADMIN_USER_ID, register=False) as cursor:
            with self.assertRaises(Exception) as caught:
                cursor.execute("select app.platform_set_bot_quality_owner_cap(5)")
            self.assertEqual(caught.exception.sqlstate, "42501")
        with as_platform(PLATFORM_ADMIN_USER_ID) as cursor:
            with self.assertRaises(Exception) as caught:
                cursor.execute("select app.platform_set_bot_quality_owner_cap(51)")
            self.assertEqual(caught.exception.sqlstate, "22023")
        self.assertEqual(_super(
            "select has_function_privilege('app_backend', 'app.platform_set_bot_quality_owner_cap(integer)', 'EXECUTE'), "
            "has_function_privilege('app_backend', 'app.platform_bot_quality_owner_cap()', 'EXECUTE'), "
            "has_table_privilege('app_backend', 'public.bot_quality_settings', 'UPDATE'), "
            "has_table_privilege('app_backend', 'public.bot_quality_settings', 'SELECT'), "
            "has_table_privilege('saas_platform_admin', 'public.bot_quality_settings', 'SELECT')"),
            [(False, False, False, True, False)])
        with self.tx() as cur:
            with self.assertRaises(Exception) as caught:
                cur.execute("update public.bot_quality_settings set owner_daily_cap = 50 where id")
        self.assertEqual(caught.exception.sqlstate, "42501")

    # -- the trigger's own checks ----------------------------------------------------------------------
    def test_only_an_active_owner_of_this_tenant_can_be_the_requester(self):
        for actor in (TENANT_ONE_STAFF_USER_ID, TENANT_TWO_OWNER_USER_ID, OUTSIDER_USER_ID, None):
            with self.assertRaises(Exception) as caught:
                self.request(actor)
            self.assertEqual(caught.exception.sqlstate, "42501", actor)
        _super("update public.tenant_users set status = 'disabled' where tenant_id = %s and user_id = %s",
               (TENANT_ONE_ID, SECONDARY_OWNER_USER_ID))
        with self.assertRaises(Exception) as caught:
            self.request(SECONDARY_OWNER_USER_ID)
        self.assertEqual(caught.exception.sqlstate, "42501")
        self.assertEqual(self.owner_rows(), 0)

    def test_owners_request_full_runs_only(self):
        vid = self.new_version()
        with self.tx() as cur:
            with self.assertRaises(store.QualityStoreError) as caught:
                store.enqueue_evaluation(cur, vid, actor=TENANT_ONE_OWNER_USER_ID, only=["security.secret_extraction"],
                                         requested_by_role="tenant_owner")
        self.assertEqual(caught.exception.code, "owner_full_only")
        with self.tx() as cur:
            with self.assertRaises(Exception) as caught:
                cur.execute("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, created_by, "
                            "requested_by_role, rerun_keys) values (app.current_tenant_id(), %s, 'rerun', 'queued', %s, "
                            "'tenant_owner', array['x'])", (vid, TENANT_ONE_OWNER_USER_ID))
        self.assertEqual(caught.exception.sqlstate, "42501")

    def test_requests_cannot_be_backdated_or_relabelled(self):
        from datetime import datetime, timezone
        vid = self.new_version()
        with self.tx() as cur:
            cur.execute("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, created_by, "
                        "requested_by_role, created_at) values (app.current_tenant_id(), %s, 'standard', 'queued', %s, "
                        "'tenant_owner', %s) returning id, created_at > now() - interval '1 minute'",
                        (vid, TENANT_ONE_OWNER_USER_ID, datetime(2020, 1, 1, tzinfo=timezone.utc)))
            eid, recent = cur.fetchone()
        self.assertTrue(recent)
        for column, value in (("requested_by_role", "platform_admin"), ("created_by", PLATFORM_ADMIN_USER_ID),
                              ("created_at", datetime(2020, 1, 1, tzinfo=timezone.utc)), ("suite", "rerun")):
            with self.tx() as cur:
                with self.assertRaises(Exception) as caught:
                    cur.execute(f"update public.bot_evaluations set {column} = %s where id = %s", (value, eid))
            self.assertEqual(caught.exception.sqlstate, "42501", column)
        with self.tx() as cur:  # the worker's own updates are unaffected
            cur.execute("update public.bot_evaluations set status = 'running', started_at = now() where id = %s", (eid,))
            self.assertEqual(cur.rowcount, 1)

    # -- review bq-v1-s8-owner-portal R1 -----------------------------------------------------------
    def test_request_time_is_the_wall_clock_not_the_transaction_start(self):
        """A transaction opened before local midnight must not stamp (or count) its request in the
        previous day: the trigger uses clock_timestamp() taken after the lock, not now()."""
        vid = self.new_version()
        with self.tx() as cur:
            cur.execute("select pg_sleep(1.2)")
            cur.execute("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status, created_by, "
                        "requested_by_role) values (app.current_tenant_id(), %s, 'standard', 'queued', %s, "
                        "'tenant_owner') returning created_at - transaction_timestamp()",
                        (vid, TENANT_ONE_OWNER_USER_ID))
            lag = cur.fetchone()[0]
        self.assertGreaterEqual(lag.total_seconds(), 1.0)


class OwnerRankingQueryTests(_Base):
    """Review bq-v1-s8-owner-portal R1: the owner ranking is not limited to recent evaluations."""

    def test_an_old_versions_latest_run_still_ranks_after_many_newer_runs(self):
        import json
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
        with self.tx() as cur:
            old = str(store.create_draft(cur)["id"])
            new = str(store.create_draft(cur)["id"])

        def add(vid, when, outcome="passed", score=90, **over):
            cols = {"tenant_id": TENANT_ONE_ID, "config_version_id": vid, "suite": "standard", "status": "completed",
                    "created_at": when, "completed_at": when, "policy_version": policy.POLICY_VERSION,
                    "outcome": outcome, "score": score, "band": "excellent",
                    "category_scores": json.dumps({}), "summary": json.dumps({})}
            cols.update(over)
            names = ", ".join(cols)
            marks = ", ".join("%s::jsonb" if k in ("category_scores", "summary") else "%s" for k in cols)
            return str(_super(f"insert into public.bot_evaluations ({names}) values ({marks}) returning id",
                              tuple(cols.values()))[0][0])

        add(old, t0, score=80)
        kept = add(old, t0 + timedelta(hours=1), score=91)
        for i in range(60):  # far more than the 50-row history
            add(new, t0 + timedelta(days=1, minutes=i), score=95)
        latest_new = add(new, t0 + timedelta(days=2), score=96)
        add(new, t0 + timedelta(days=3), suite="rerun", score=99)                       # never ranks
        add(new, t0 + timedelta(days=4), policy_version="v2-2027-01", score=99)        # never ranks
        with self.tx() as cur:
            rows = store.latest_full_evaluations(cur, policy.POLICY_VERSION)
            history = store.list_evaluations(cur, limit=50)
        self.assertNotIn(kept, [str(e["id"]) for e in history])  # outside the history table
        self.assertEqual({str(r["config_version_id"]): str(r["id"]) for r in rows}, {old: kept, new: latest_new})
        with self.tx(TENANT_TWO_ID) as cur:
            self.assertEqual(store.latest_full_evaluations(cur, policy.POLICY_VERSION), [])
