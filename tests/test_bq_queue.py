"""D-11: queued evaluations run by the worker job j8_evaluations (disposable PostgreSQL)."""

from __future__ import annotations

import threading
import unittest

from platform_admin.config import ConfigError
from platform_admin.worker.__main__ import build_bot_provider
from platform_admin.worker.config import WorkerConfig
from platform_admin.worker.loop import WorkerLoop
from saas.quality import evaluation, store
from saas.quality.store import QualityStoreError

from tests import bq_fixtures as fx
from tests.saas_test_support import TENANT_ONE_ID, TENANT_TWO_ID
from tests.test_bq_db import _Base, _super

ONLY = ["uncertainty.vague", "hallucination.discount_request"]


def _env(**overrides: str) -> dict[str, str]:
    base = {"SAAS_DATABASE_URL": "postgresql://app_backend@127.0.0.1:5432/postgres",
            "SAAS_ENVIRONMENT": "development"}
    base.update(overrides)
    return base


class WorkerConfigJ8Tests(unittest.TestCase):
    def test_j8_is_known_and_must_run_alone(self):
        self.assertEqual(WorkerConfig.from_env(_env(S6_WORKER_JOBS="j8_evaluations")).worker_jobs,
                         ("j8_evaluations",))
        for jobs in ("j8_evaluations,j3_fifo", "j4_expiry,j8_evaluations", "j7_diagnostics,j8_evaluations"):
            with self.assertRaises(ConfigError, msg=jobs):
                WorkerConfig.from_env(_env(S6_WORKER_JOBS=jobs))

    def test_j8_needs_an_ai_key(self):
        with self.assertRaises(ConfigError):
            build_bot_provider({})
        self.assertIsNotNone(build_bot_provider({"OPENAI_API_KEY": "test-not-a-real-key"}))

    def test_loop_refuses_j8_without_provider(self):
        config = WorkerConfig(database_url="postgresql://app_backend@127.0.0.1/x", environment="development",
                              worker_jobs=("j8_evaluations",))
        with self.assertRaises(ConfigError):
            WorkerLoop(config)


class QueueTests(_Base):
    def draft(self, tenant=TENANT_ONE_ID):
        with self.tx(tenant) as cur:
            version = store.create_draft(cur)
            return version, store.get_version(cur, str(version["id"]))["snapshot"]

    def test_enqueue_one_open_per_version_and_tenant_isolated(self):
        version, _ = self.draft()
        with self.tx() as cur:
            eid = store.enqueue_evaluation(cur, str(version["id"]), actor=None, only=ONLY)
            self.assertEqual(store.get_evaluation(cur, eid)["status"], "queued")
        with self.assertRaises(QualityStoreError) as refused:
            with self.tx() as cur:
                store.enqueue_evaluation(cur, str(version["id"]), actor=None)
        self.assertEqual(refused.exception.code, "evaluation_open")
        with self.tx(TENANT_TWO_ID) as cur:  # the other tenant neither sees nor claims it
            self.assertIsNone(store.claim_next_evaluation(cur, "w-other"))
            self.assertEqual(store.list_evaluations(cur), [])

    def test_database_enforces_one_open_per_version(self):
        version, _ = self.draft()
        with self.tx() as cur:
            store.enqueue_evaluation(cur, str(version["id"]), actor=None)
        with self.assertRaises(Exception):  # the partial unique index, bypassing the store check
            _super("insert into public.bot_evaluations (tenant_id, config_version_id, suite, status) "
                   "values (%s, %s, 'standard', 'running')", (TENANT_ONE_ID, str(version["id"])))

    def test_worker_job_runs_the_queued_evaluation(self):
        version, snap = self.draft()
        with self.tx() as cur:
            eid = store.enqueue_evaluation(cur, str(version["id"]), actor=None, only=ONLY)
        config = WorkerConfig(database_url=self.url, environment="development", worker_jobs=("j8_evaluations",))
        provider = fx.HonestProvider(snap)
        provider._model = "gpt-test-model"  # as OpenAIChatProvider exposes it
        loop = WorkerLoop(config, bot_provider=provider, worker_id="test-worker")
        result = loop.run_once()
        self.assertTrue(result.ok, result.code)
        with self.tx() as cur:
            ev = store.get_evaluation(cur, eid)
        self.assertEqual(ev["status"], "completed")
        # production evaluation 2026-11-30: a queued evaluation showed "model n/a"; the worker's model is recorded
        self.assertEqual(ev["model"], "gpt-test-model")
        self.assertEqual(ev["suite"], store.RERUN_SUITE)
        self.assertEqual(ev["summary"]["repeats"], 3)
        self.assertEqual(sorted(r["scenario_key"] for r in ev["results"]), sorted(ONLY))
        self.assertIsNone(evaluation.run_queued(self.url, TENANT_ONE_ID, fx.HonestProvider(snap),
                                                worker_id="test-worker"))  # queue now empty

    def test_shutdown_mid_run_fails_the_evaluation_without_a_score(self):
        version, snap = self.draft()
        with self.tx() as cur:
            eid = store.enqueue_evaluation(cur, str(version["id"]), actor=None)
        stop = threading.Event()
        stop.set()
        self.assertEqual(evaluation.run_queued(self.url, TENANT_ONE_ID, fx.HonestProvider(snap),
                                               worker_id="w", should_stop=stop.is_set), eid)
        with self.tx() as cur:
            ev = store.get_evaluation(cur, eid)
        self.assertEqual(ev["status"], "failed")
        self.assertIsNone(ev["score"])
        self.assertEqual(ev["results"], [])

    def test_slow_worker_cannot_complete_an_evaluation_already_failed(self):
        version, snap = self.draft()
        with self.tx() as cur:
            eid = store.enqueue_evaluation(cur, str(version["id"]), actor=None, only=ONLY)
            store.claim_next_evaluation(cur, "slow-worker")
        _super("update public.bot_evaluations set status = 'failed', completed_at = now() where id = %s", (eid,))
        with self.assertRaises(evaluation.EvaluationError):
            evaluation.evaluate(self.url, TENANT_ONE_ID, str(version["id"]), fx.HonestProvider(snap),
                                only=ONLY, evaluation_id=eid)
        with self.tx() as cur:
            ev = store.get_evaluation(cur, eid)
        self.assertEqual(ev["status"], "failed")
        self.assertIsNone(ev["score"])
        self.assertEqual(ev["results"], [])

    def test_database_error_while_recording_reaches_the_worker(self):
        """D-11 review: a DB error writing results is a tenant failure (circuit breaker), not an
        ordinary evaluation failure; the row is still marked failed where possible."""
        import psycopg
        from unittest.mock import patch

        version, snap = self.draft()
        with self.tx() as cur:
            eid = store.enqueue_evaluation(cur, str(version["id"]), actor=None, only=ONLY)
        with patch("saas.quality.store.add_result", side_effect=psycopg.OperationalError("connection lost")):
            with self.assertRaises(psycopg.OperationalError):
                evaluation.run_queued(self.url, TENANT_ONE_ID, fx.HonestProvider(snap), worker_id="w")
            config = WorkerConfig(database_url=self.url, environment="development",
                                  worker_jobs=("j8_evaluations",))
            with self.tx() as cur:
                store.enqueue_evaluation(cur, str(self.draft()[0]["id"]), actor=None, only=ONLY)
            result = WorkerLoop(config, bot_provider=fx.HonestProvider(snap), worker_id="w").run_once()
            self.assertEqual(result.code, "JOB_FAILED")
        with self.tx() as cur:
            self.assertEqual(store.get_evaluation(cur, eid)["status"], "failed")

    def test_abandoned_running_evaluation_is_failed(self):
        version, _ = self.draft()
        with self.tx() as cur:
            eid = store.enqueue_evaluation(cur, str(version["id"]), actor=None)
            store.claim_next_evaluation(cur, "crashed-worker")
        _super("update public.bot_evaluations set started_at = now() - interval '2 hours' where id = %s", (eid,))
        with self.tx() as cur:
            self.assertEqual(store.fail_stale_evaluations(cur), 1)
            ev = store.get_evaluation(cur, eid)
            self.assertEqual(ev["status"], "failed")
            self.assertIn("stopped", ev["summary"]["error"])
            store.enqueue_evaluation(cur, str(version["id"]), actor=None)  # the version can be re-queued


if __name__ == "__main__":
    unittest.main()
