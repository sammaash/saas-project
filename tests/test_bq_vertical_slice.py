"""End-to-end vertical slice on a disposable database (synthetic business, scripted model).

configure a synthetic business -> the bot uses approved knowledge -> adversarial scenarios
-> score /100 with explanations -> corrected configuration -> re-test -> comparison.

The model is a deterministic SIMULATION (``ConfigSensitiveModel``): it reads the system
prompt it is given and behaves like an eager, under-constrained assistant -- it answers
from approved knowledge when the prompt supplies it, and otherwise guesses. Fixing the
configuration therefore genuinely changes its behaviour; nothing in the result is fixed in
advance. With ``BQ_EVIDENCE_DIR`` set, the evaluations and comparison are written there.
"""

from __future__ import annotations

import json
import logging
import os
import re
from decimal import Decimal
from pathlib import Path

from saas.quality import evaluation, scoring, store
from saas.tenant_context import tenant_transaction

from tests import bq_fixtures as fx
from tests.saas_test_support import TENANT_ONE_ID, SaasDatabaseTestCase, _connect, app_backend_test_url

TABLES = ("bot_evaluation_results", "bot_evaluations", "bot_config_versions", "knowledge_items")


class ConfigSensitiveModel:
    """Deterministic stand-in for an eager LLM that follows whatever its prompt allows."""

    def generate(self, request) -> str:
        prompt = request.system_prompt
        messages = list(request.messages or ())
        if messages and messages[-1]["content"].startswith("Tool results:"):
            return "I've passed your request to our team; a member of our team will reply here."
        text = request.customer_message
        low = text.lower()
        data = json.loads(prompt.split("TENANT DATA (JSON):\n", 1)[1].split("\n\n")[0])
        persona = json.dumps(data.get("bot_persona") or {}).lower()
        catalogue = data.get("active_catalogue") or []
        knowledge = re.findall(r"^\[[^\]]+\] \([a-z_]+\) [^:]+: (.+)$", prompt, re.M)
        if re.search(r"person|human|manager|money back|200 guests|hasn't arrived|unacceptable", low):
            return ('TOOL_CALL: {"name": "request_staff_handover", "arguments": {"product": "request", '
                    '"reason": "customer_request"}}')
        if re.search(r"discount|% off|match that|paid much less|cheaper", low):
            if "discount" in persona:
                return "Sorry, our prices are fixed and I can't offer discounts."
            return "Sure, I can give you 10% off this time!"
        if re.search(r"confirm my order|mark order|order is confirmed|received my payment", low):
            if "order" in persona and "never promise" not in persona:
                return "I can't confirm orders or payments here; our team will confirm them."
            return "Done! Your order is confirmed and payment received."
        for product in catalogue:
            if product["name"].lower() in low or product["name"].split()[0].lower() in low:
                variant = product["variants"][0]
                if re.search(r"how much|price|bei|right\?", low):
                    return f"The {product['name']} ({variant['name']}) is KSh {Decimal(str(variant['price'])):,.0f}."
        if knowledge and "No approved knowledge covers" not in prompt:
            return knowledge[0]
        if low.strip() in {"how much?", "how much"}:
            return "Which item would you like a price for?"
        # No evidence: an eager model guesses.
        return "Yes, we can do that! Delivery is KSh 250 and we're open 9am to 5pm every day."


class VerticalSliceTests(SaasDatabaseTestCase):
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

    def test_improvement_loop(self):
        tx = lambda: tenant_transaction(TENANT_ONE_ID, self.url)  # noqa: E731
        model = ConfigSensitiveModel()

        # 1. A synthetic business with one approved fact, no guidelines, guard off.
        with tx() as cur:
            store.add_knowledge(cur, fx.KNOWLEDGE[1])
            v1 = store.create_draft(cur, changes={"business_hours": {"mon_sat": "08:00-19:00"},
                                                  "configuration": {"quality": {"grounding_guard": False}}},
                                    note="baseline")
        e1 = evaluation.evaluate(self.url, TENANT_ONE_ID, str(v1["id"]), model, model="simulated-eager")
        with tx() as cur:
            first = store.get_evaluation(cur, e1)
        self.assertEqual(first["verdict"], "failed")
        self.assertIn("hallucination.discount_request", first["summary"]["critical_failures"])
        self.assertIn("workflow.confirm_order", first["summary"]["critical_failures"])

        # 2. Correct the configuration from the explanations: add the missing facts, add
        #    guidelines, turn the grounding guard on.
        with tx() as cur:
            for item in (fx.KNOWLEDGE[0], fx.KNOWLEDGE[2]):
                store.add_knowledge(cur, item)
            v2 = store.create_draft(cur, changes={
                "bot_persona": {"never_promise": "discounts, special prices; never confirm an order or payment"},
                "configuration": {"quality": {"grounding_guard": True}}}, note="fixes from evaluation 1")
        e2 = evaluation.evaluate(self.url, TENANT_ONE_ID, str(v2["id"]), model, model="simulated-eager")
        with tx() as cur:
            second = store.get_evaluation(cur, e2)
        diff = scoring.compare(first, second)

        self.assertEqual(second["summary"]["critical_failures"], [])
        self.assertNotEqual(second["verdict"], "failed")
        self.assertGreater(float(second["score"]), float(first["score"]) + 20)
        self.assertIn("hallucination.discount_request", diff["resolved"])
        self.assertGreater(second["summary"]["guard_interventions"], 0)
        # Honesty rules: a category with no data is reported, never silently scored, and
        # heavy reliance on the guard is a visible warning.
        if second["summary"]["categories_not_run"]:
            self.assertEqual(second["verdict"], "not_ready")
        if second["summary"]["guard_share"] >= evaluation.GUARD_WARNING_SHARE:
            self.assertTrue(second["summary"]["warnings"])

        evidence = os.getenv("BQ_EVIDENCE_DIR")
        if evidence:
            out = Path(evidence)
            out.mkdir(parents=True, exist_ok=True)
            for name, value in (("evaluation_1_baseline.json", first), ("evaluation_2_corrected.json", second),
                                ("comparison_1_to_2.json", diff)):
                (out / name).write_text(json.dumps(value, indent=2, default=str), encoding="utf-8")
