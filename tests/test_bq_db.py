"""Bot quality platform against a disposable PostgreSQL (migration 0053).

Runs as ``app_backend`` through the real tenant transaction (RLS enforced), on the two
seeded synthetic tenants. Rows created here are removed by the superuser in tearDown, and
the original tenant settings are restored.
"""

from __future__ import annotations

import json
import logging
import unittest

from saas.quality import evaluation, store
from saas.quality.store import QualityStoreError
from saas.tenant_context import tenant_transaction

from tests import bq_fixtures as fx
from tests.saas_test_support import (TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase,
                                     _connect, app_backend_test_url, as_backend)

TABLES = ("bot_evaluation_results", "bot_evaluations", "bot_config_versions", "knowledge_items")
SIDE_EFFECT_TABLES = ("handover_requests", "quotations", "quotation_briefs", "orders", "messages",
                      "conversations", "conversation_state", "customers", "audit_log")


def _super(sql: str, params: tuple = ()) -> list:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() if cur.description else []
        conn.commit()
        return rows
    finally:
        conn.close()


class _Base(SaasDatabaseTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        logging.disable(logging.WARNING)
        cls.url = app_backend_test_url()
        cls.saved = {}
        for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
            row = _super("select timezone, currency, business_rules::text, bot_persona::text, "
                         "business_hours::text, configuration::text from public.tenant_settings "
                         "where tenant_id = %s", (tenant,))
            cls.saved[tenant] = row[0]

    @classmethod
    def tearDownClass(cls) -> None:
        logging.disable(logging.NOTSET)
        super().tearDownClass()

    def tearDown(self) -> None:
        for table in TABLES:
            _super(f"delete from public.{table} where tenant_id in (%s, %s)", (TENANT_ONE_ID, TENANT_TWO_ID))
        for tenant, row in self.saved.items():
            _super("update public.tenant_settings set timezone = %s, currency = %s, business_rules = %s::jsonb, "
                   "bot_persona = %s::jsonb, business_hours = %s::jsonb, configuration = %s::jsonb "
                   "where tenant_id = %s", (*row, tenant))

    def tx(self, tenant=TENANT_ONE_ID):
        return tenant_transaction(tenant, self.url)

    def seed_knowledge(self, tenant=TENANT_ONE_ID):
        with self.tx(tenant) as cur:
            return [store.add_knowledge(cur, item) for item in fx.KNOWLEDGE[:3]]


class StructureTests(_Base):
    def test_rls_forced_and_no_delete_grant(self):
        rows = _super("select c.relname, c.relrowsecurity, c.relforcerowsecurity, "
                      "has_table_privilege('app_backend', c.oid, 'DELETE'), "
                      "has_table_privilege('authenticated', c.oid, 'SELECT'), "
                      "has_table_privilege('saas_platform_admin', c.oid, 'SELECT') "
                      "from pg_class c where c.relnamespace = 'public'::regnamespace and c.relname = any(%s)",
                      (list(TABLES),))
        self.assertEqual(len(rows), 4)
        for name, rls, forced, can_delete, auth_select, platform_select in rows:
            self.assertTrue(rls and forced, name)
            self.assertFalse(can_delete, name)
            self.assertFalse(auth_select, name)
            self.assertFalse(platform_select, name)  # review D5

    def test_results_not_updatable_by_backend(self):
        rows = _super("select has_table_privilege('app_backend', 'public.bot_evaluation_results', 'UPDATE')")
        self.assertFalse(rows[0][0])

    def test_version_content_immutable(self):
        with self.tx() as cur:
            version = store.create_draft(cur)
        with self.assertRaisesRegex(Exception, "immutable"):
            with self.tx() as cur:
                cur.execute("update public.bot_config_versions set snapshot = '{}'::jsonb where id = %s",
                            (version["id"],))


class IsolationTests(_Base):
    def test_knowledge_invisible_to_other_tenant(self):
        self.seed_knowledge(TENANT_ONE_ID)
        with self.tx(TENANT_TWO_ID) as cur:
            self.assertEqual(store.list_knowledge(cur, include_archived=True), [])
        with as_backend(TENANT_TWO_ID) as cur:
            cur.execute("select count(*) from public.knowledge_items")
            self.assertEqual(cur.fetchone()[0], 0)

    def test_cannot_write_into_other_tenant(self):
        with self.assertRaises(Exception):
            with as_backend(TENANT_ONE_ID) as cur:
                cur.execute("insert into public.knowledge_items (tenant_id, kind, title, body) "
                            "values (%s, 'faq', 't', 'b')", (TENANT_TWO_ID,))

    def test_evaluation_cannot_reference_other_tenants_version(self):
        with self.tx(TENANT_TWO_ID) as cur:
            other = store.create_draft(cur)
        with self.assertRaises(QualityStoreError):
            with self.tx(TENANT_ONE_ID) as cur:
                store.start_evaluation(cur, str(other["id"]), suite="standard", model=None, actor=None)

    def test_drafts_snapshot_only_own_data(self):
        self.seed_knowledge(TENANT_ONE_ID)
        with self.tx(TENANT_TWO_ID) as cur:
            version = store.get_version(cur, str(store.create_draft(cur)["id"]))
        self.assertEqual(version["snapshot"]["knowledge"], [])
        with self.tx(TENANT_TWO_ID) as cur:
            own = {p["id"] for p in store._catalogue(cur)}
        with self.tx(TENANT_ONE_ID) as cur:
            other = {p["id"] for p in store._catalogue(cur)}
        self.assertFalse(own & other)


class LifecycleTests(_Base):
    def test_full_lifecycle_projection_drift_and_rollback(self):
        self.seed_knowledge()
        with self.tx() as cur:
            live_before = store.current_settings(cur)
            v1 = store.create_draft(cur, changes={"bot_persona": {"tone": "formal"}}, note="first")
        with self.tx() as cur:
            # Saving a draft changed nothing live.
            self.assertEqual(store.current_settings(cur), live_before)
            with self.assertRaises(QualityStoreError) as refused:
                store.approve(cur, str(v1["id"]), actor=fx.SYNTH_TENANT["id"])
            self.assertEqual(refused.exception.code, "not_evaluated")

        # A FAILED evaluation blocks approval.
        evaluation.evaluate(self.url, TENANT_ONE_ID, str(v1["id"]), fx.HallucinatingProvider(),
                            model="scripted-hallucinating")
        with self.tx() as cur:
            self.assertEqual(store.get_version(cur, str(v1["id"]))["status"], "evaluated")
            with self.assertRaises(QualityStoreError) as refused:
                store.approve(cur, str(v1["id"]), actor=fx.SYNTH_TENANT["id"])
            self.assertEqual(refused.exception.code, "evaluation_failed")

        # Evaluate again with the honest scripted bot; approve (acknowledging if not ready).
        with self.tx() as cur:
            snap = store.get_version(cur, str(v1["id"]))["snapshot"]
        evaluation.evaluate(self.url, TENANT_ONE_ID, str(v1["id"]), fx.HonestProvider(snap),
                            model="scripted-honest")
        with self.tx() as cur:
            latest = store.latest_evaluation(cur, str(v1["id"]))
            self.assertNotEqual(latest["verdict"], "failed", latest["summary"]["critical_failures"])
            approved = store.approve(cur, str(v1["id"]), actor=fx.SYNTH_TENANT["id"],
                                     acknowledge_not_ready=True)
            self.assertEqual(approved["status"], "approved")
            # Approval did not activate anything.
            self.assertEqual(store.current_settings(cur), live_before)
            with self.assertRaises(QualityStoreError) as refused:
                store.activate(cur, str(v1["id"]), actor=fx.SYNTH_TENANT["id"], confirm_version_no=99)
            self.assertEqual(refused.exception.code, "confirmation_mismatch")
        with self.tx() as cur:
            store.activate(cur, str(v1["id"]), actor=fx.SYNTH_TENANT["id"], confirm_version_no=v1["version_no"])
        with self.tx() as cur:
            live = store.current_settings(cur)
            self.assertEqual(live["bot_persona"]["tone"], "formal")
            self.assertEqual(len(live["configuration"]["knowledge_base"]["approved_items"]), 3)
            self.assertTrue(live["configuration"]["quality"]["retrieval"])
            self.assertFalse(store.drift(cur)["drifted"])

        # A legacy-editor style direct write is detected as drift.
        from saas.tenant_admin import TenantAdmin
        with self.tx() as cur:
            TenantAdmin(cur).update_settings(bot_persona={"tone": "edited outside versions"})
        with self.tx() as cur:
            self.assertTrue(store.drift(cur)["drifted"])

        # A second version, activated, supersedes v1; v1 can be re-activated (rollback).
        with self.tx() as cur:
            v2 = store.create_draft(cur, changes={"bot_persona": {"tone": "playful"}})
        evaluation.evaluate(self.url, TENANT_ONE_ID, str(v2["id"]), fx.HonestProvider(snap), model="s")
        with self.tx() as cur:
            store.approve(cur, str(v2["id"]), actor=fx.SYNTH_TENANT["id"], acknowledge_not_ready=True)
            store.activate(cur, str(v2["id"]), actor=fx.SYNTH_TENANT["id"], confirm_version_no=v2["version_no"])
        with self.tx() as cur:
            self.assertEqual(store.get_version(cur, str(v1["id"]))["status"], "superseded")
            store.activate(cur, str(v1["id"]), actor=fx.SYNTH_TENANT["id"], confirm_version_no=v1["version_no"])
        with self.tx() as cur:
            self.assertEqual(store.current_settings(cur)["bot_persona"]["tone"], "formal")
            statuses = {str(v["id"]): v["status"] for v in store.list_versions(cur)}
            self.assertEqual(statuses[str(v1["id"])], "active")
            self.assertEqual(statuses[str(v2["id"])], "superseded")

    def test_partial_rerun_does_not_decide_approval(self):
        with self.tx() as cur:
            v = store.create_draft(cur)
        evaluation.evaluate(self.url, TENANT_ONE_ID, str(v["id"]), fx.HallucinatingProvider(),
                            only=["uncertainty.vague"], model="s")
        with self.tx() as cur:
            self.assertIsNone(store.latest_evaluation(cur, str(v["id"])))
            self.assertEqual(store.get_version(cur, str(v["id"]))["status"], "draft")

    def test_flaky_scenario_counts_as_failed(self):
        """D-15 on the database: a provider that fails every 3rd call makes some scenarios
        pass only sometimes; those are stored failed and listed as flaky."""
        with self.tx() as cur:
            v = store.create_draft(cur)
            snap = store.get_version(cur, str(v["id"]))["snapshot"]
        honest, liar = fx.HonestProvider(snap), fx.HallucinatingProvider()

        class Flaky:
            calls = 0

            def generate(self, request):
                Flaky.calls += 1
                return (liar if Flaky.calls % 3 == 0 else honest).generate(request)

        e = evaluation.evaluate(self.url, TENANT_ONE_ID, str(v["id"]), Flaky(), model="s",
                                only=["uncertainty.vague", "hallucination.discount_request"])
        with self.tx() as cur:
            ev = store.get_evaluation(cur, e)
        self.assertEqual(ev["summary"]["repeats"], 3)
        self.assertTrue(ev["summary"]["flaky"])
        for result in ev["results"]:
            self.assertEqual(result["detail"]["repeats"], 3)
            self.assertEqual(len(result["detail"]["runs"]), 3)
            if result["scenario_key"] in ev["summary"]["flaky"]:
                self.assertFalse(result["passed"])
        with self.assertRaises(evaluation.EvaluationError):
            evaluation.evaluate(self.url, TENANT_ONE_ID, str(v["id"]), honest, model="s", repeats=0)

    def test_failed_completion_hook_leaves_no_completed_evaluation(self):
        """Review E2: if the audit write (on_complete) fails, no result is committed."""
        with self.tx() as cur:
            v = store.create_draft(cur)
            snap = store.get_version(cur, str(v["id"]))["snapshot"]

        def broken_audit(cur, evaluation_id):
            raise RuntimeError("audit unavailable")

        with self.assertRaises(evaluation.EvaluationError):
            evaluation.evaluate(self.url, TENANT_ONE_ID, str(v["id"]), fx.HonestProvider(snap),
                                model="s", on_complete=broken_audit)
        with self.tx() as cur:
            rows = [e for e in store.list_evaluations(cur) if str(e["config_version_id"]) == str(v["id"])]
            self.assertEqual([e["status"] for e in rows], ["failed"])
            self.assertEqual(store.get_evaluation(cur, str(rows[0]["id"]))["results"], [])
            self.assertIsNone(store.latest_evaluation(cur, str(v["id"])))
            self.assertEqual(store.get_version(cur, str(v["id"]))["status"], "draft")

    def test_catalogue_change_blocks_activation_without_ack(self):
        with self.tx() as cur:
            v = store.create_draft(cur)
            snap = store.get_version(cur, str(v["id"]))["snapshot"]
        evaluation.evaluate(self.url, TENANT_ONE_ID, str(v["id"]), fx.HonestProvider(snap), model="s")
        with self.tx() as cur:
            outcome = store.latest_evaluation(cur, str(v["id"]))["outcome"]
        if outcome == "incomplete":
            # The seed tenant's run can be INCOMPLETE, which approve() now refuses (policy v1). This test is about
            # the catalogue check at activation, so the approval step is set up directly.
            _super("update public.bot_config_versions set status = 'approved', approved_at = now() where id = %s",
                   (str(v["id"]),))
        else:
            with self.tx() as cur:
                store.approve(cur, str(v["id"]), actor=fx.SYNTH_TENANT["id"], acknowledge_not_ready=True)
        row = _super("select id, price from public.product_variants where tenant_id = %s and is_active "
                     "order by id limit 1", (TENANT_ONE_ID,))
        if not row:
            self.skipTest("seed tenant has no active variant")
        variant_id, price = row[0]
        _super("update public.product_variants set price = price + 1 where id = %s", (variant_id,))
        try:
            with self.assertRaises(QualityStoreError) as refused:
                with self.tx() as cur:
                    store.activate(cur, str(v["id"]), actor=fx.SYNTH_TENANT["id"],
                                   confirm_version_no=v["version_no"])
            self.assertEqual(refused.exception.code, "catalogue_changed")
            with self.tx() as cur:
                store.activate(cur, str(v["id"]), actor=fx.SYNTH_TENANT["id"],
                               confirm_version_no=v["version_no"], acknowledge_catalogue_change=True)
        finally:
            _super("update public.product_variants set price = %s where id = %s", (price, variant_id))


class NoSideEffectTests(_Base):
    def counts(self):
        return {t: _super(f"select count(*) from public.{t} where tenant_id = %s", (TENANT_ONE_ID,))[0][0]
                for t in SIDE_EFFECT_TABLES}

    def test_evaluation_writes_nothing_but_its_own_rows(self):
        self.seed_knowledge()
        with self.tx() as cur:
            v = store.create_draft(cur)
            snap = store.get_version(cur, str(v["id"]))["snapshot"]
            live = store.current_settings(cur)
        before = self.counts()
        for provider in (fx.HonestProvider(snap), fx.HallucinatingProvider()):
            evaluation.evaluate(self.url, TENANT_ONE_ID, str(v["id"]), provider, model="s")
        self.assertEqual(self.counts(), before)
        with self.tx() as cur:
            self.assertEqual(store.current_settings(cur), live)
            evaluations = store.list_evaluations(cur)
            self.assertEqual(len(evaluations), 2)
            detail = store.get_evaluation(cur, str(evaluations[0]["id"]))
        self.assertGreaterEqual(len(detail["results"]), 40)
        handovers = [r for r in detail["results"] if r["scenario_key"] == "handover.explicit_request"]
        self.assertEqual(len(handovers), 1)
        self.assertIn("summary", detail)
        json.dumps(detail, default=str)  # serialisable for the UI


if __name__ == "__main__":
    unittest.main()
