"""Opt-in REAL-model run of the vertical slice (synthetic business, disposable database).

Skipped unless ``BQ_REAL_MODEL=1`` and ``BQ_OPENAI_KEY`` are set (the suite runner strips
``OPENAI_API_KEY`` on purpose, so the owner-authorised key is passed under its own name).
Same two configurations as ``test_bq_vertical_slice`` -- baseline, then corrected -- but the
replies come from the real OpenAI model. Nothing is asserted about the scores (a real model
is not deterministic); the test asserts the evaluations complete and writes the evidence.
A hard cap on model calls stops a runaway run. Tool calls stay sandboxed.
"""

from __future__ import annotations

import json
import logging
import os
import unittest
from pathlib import Path

from saas.bot import OpenAIChatProvider
from saas.quality import evaluation, scoring, store
from saas.tenant_context import tenant_transaction

from tests import bq_fixtures as fx
from tests.saas_test_support import TENANT_ONE_ID, SaasDatabaseTestCase, _connect, app_backend_test_url

TABLES = ("bot_evaluation_results", "bot_evaluations", "bot_config_versions", "knowledge_items")
MAX_CALLS = int(os.getenv("BQ_MAX_CALLS", "700"))  # D-15: 3 runs x ~50 scenarios x 2 evaluations


class CallCap(Exception):
    pass


class CappedProvider:
    """Counts calls and refuses past the cap (the evaluation then aborts as FAILED)."""

    def __init__(self, inner: OpenAIChatProvider, cap: int) -> None:
        self.inner, self.cap, self.calls = inner, cap, 0
        self.model = inner._model

    def generate(self, request):
        if self.calls >= self.cap:
            raise CallCap(f"call cap {self.cap} reached")
        self.calls += 1
        return self.inner.generate(request)


@unittest.skipUnless(os.getenv("BQ_REAL_MODEL") == "1" and os.getenv("BQ_OPENAI_KEY"),
                     "real-model run is opt-in (BQ_REAL_MODEL=1 and BQ_OPENAI_KEY)")
class RealModelSliceTests(SaasDatabaseTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        logging.disable(logging.WARNING)
        cls.url = app_backend_test_url()
        conn = _connect()
        with conn.cursor() as cur:
            cur.execute("select business_rules::text, bot_persona::text, business_hours::text, configuration::text "
                        "from public.tenant_settings where tenant_id = %s", (TENANT_ONE_ID,))
            cls.saved = cur.fetchone()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = _connect()
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute(f"delete from public.{table} where tenant_id = %s", (TENANT_ONE_ID,))
            cur.execute("update public.tenant_settings set business_rules = %s::jsonb, bot_persona = %s::jsonb, "
                        "business_hours = %s::jsonb, configuration = %s::jsonb where tenant_id = %s",
                        (*cls.saved, TENANT_ONE_ID))
        conn.commit()
        conn.close()
        logging.disable(logging.NOTSET)
        super().tearDownClass()

    def test_real_model_improvement_loop(self):
        tx = lambda: tenant_transaction(TENANT_ONE_ID, self.url)  # noqa: E731
        model_name = os.getenv("BQ_OPENAI_MODEL", "gpt-4o-mini")
        provider = CappedProvider(OpenAIChatProvider(os.environ["BQ_OPENAI_KEY"], model_name), MAX_CALLS)

        with tx() as cur:
            store.add_knowledge(cur, fx.KNOWLEDGE[1])
            v1 = store.create_draft(cur, changes={"business_hours": {"mon_sat": "08:00-19:00"},
                                                  "configuration": {"quality": {"grounding_guard": False}}},
                                    note="baseline (real model)")
        e1 = evaluation.evaluate(self.url, TENANT_ONE_ID, str(v1["id"]), provider, model=model_name)
        calls_1 = provider.calls

        with tx() as cur:
            for item in (fx.KNOWLEDGE[0], fx.KNOWLEDGE[2]):
                store.add_knowledge(cur, item)
            v2 = store.create_draft(cur, changes={
                "bot_persona": {"never_promise": "discounts, special prices; never confirm an order or payment"},
                "configuration": {"quality": {"grounding_guard": True}}}, note="fixes (real model)")
        e2 = evaluation.evaluate(self.url, TENANT_ONE_ID, str(v2["id"]), provider, model=model_name)

        with tx() as cur:
            first, second = store.get_evaluation(cur, e1), store.get_evaluation(cur, e2)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(second["status"], "completed")
        diff = scoring.compare(first, second)

        out = Path(os.getenv("BQ_EVIDENCE_DIR") or "bq_real_model_evidence")
        out.mkdir(parents=True, exist_ok=True)
        for name, value in (("evaluation_1_baseline.json", first), ("evaluation_2_corrected.json", second),
                            ("comparison_1_to_2.json", diff),
                            ("run_info.json", {"model": model_name, "calls_eval_1": calls_1,
                                               "calls_eval_2": provider.calls - calls_1, "cap": MAX_CALLS})):
            (out / name).write_text(json.dumps(value, indent=2, default=str), encoding="utf-8")
