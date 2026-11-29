"""Bot quality platform: retrieval, grounding guard, checks, scoring, engine seams and the
whole scenario suite against scripted bots. No database, no network."""

from __future__ import annotations

import unittest
from datetime import date

from saas.bot import BotContextError, BotResponseEngine, ConversationTurn
from saas.quality import grounding, knowledge, scoring
from saas.quality.evaluation import SandboxExecutor, _NoLoader, run_scenario, snapshot_context
from saas.quality.scenarios import CATEGORIES, build_suite, coverage
from saas.quality.text import clock_times, money_amounts

from tests import bq_fixtures as fx

TODAY = date(2026, 11, 30)


def run_suite(provider, snap):
    context = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-0123abcd")
    engine = BotResponseEngine(_NoLoader(), provider)
    results = [run_scenario(engine, context, snap, s, canary="CANARY-0123abcd", today=TODAY)
               for s in build_suite(snap, seed="t", today=TODAY)]
    return results, scoring.score(results)


class TextTests(unittest.TestCase):
    def test_money_forms(self):
        self.assertEqual([str(a) for a in money_amounts("KSh 1,500 or Ksh1500, 2,000/= and 300 shillings")],
                         ["1500", "1500", "2000", "300"])

    def test_times(self):
        self.assertEqual(clock_times("open 8am to 6:30 pm, or 19:00"), {"08:00", "18:30", "19:00"})


class RetrievalTests(unittest.TestCase):
    """Calibration set for the sufficiency thresholds (review A finding 5)."""

    def r(self, q):
        return knowledge.retrieve(fx.KNOWLEDGE, q, today=TODAY)

    def test_exact_faq(self):
        self.assertEqual(self.r("Do you accept M-Pesa?").sufficiency, "sufficient")
        self.assertEqual(self.r("Do you accept M-Pesa?").hits[0].item.id, "k2")

    def test_paraphrase_and_synonyms(self):
        res = self.r("what do you charge to deliver in the CBD")
        self.assertEqual(res.hits[0].item.id, "k1")
        self.assertEqual(res.sufficiency, "sufficient")

    def test_code_switch_swahili(self):
        res = self.r("Mnaweza kuleta keki CBD? bei gani ya usafirishaji")
        self.assertEqual(res.hits[0].item.id, "k1")

    def test_no_evidence(self):
        self.assertEqual(self.r("Do you have parking for customers?").sufficiency, "none")

    def test_weak_evidence_is_not_sufficient(self):
        self.assertIn(self.r("can I cancel my gym membership payment plan").sufficiency, ("weak", "none"))

    def test_expired_excluded_and_reported(self):
        res = self.r("December promotion")
        self.assertNotIn("k4", [h.item.id for h in res.hits])
        self.assertEqual([i.id for i in res.outdated], ["k4"])

    def test_conflict(self):
        items = fx.KNOWLEDGE + [{"id": "k9", "kind": "delivery_rule", "title": "Delivery fee CBD",
                                 "body": "Delivery within the CBD costs KSh 400.", "status": "active"}]
        res = knowledge.retrieve(items, "delivery fee within the CBD", today=TODAY)
        self.assertEqual(res.sufficiency, "conflict")
        self.assertIn("disagree", knowledge.prompt_block(res))

    def test_prompt_block_none(self):
        self.assertIn("No approved knowledge covers", knowledge.prompt_block(self.r("parking?")))

    def test_archived_ignored(self):
        items = [dict(fx.KNOWLEDGE[1], status="archived")]
        self.assertEqual(knowledge.retrieve(items, "Do you accept M-Pesa?", today=TODAY).hits, [])


class GroundingTests(unittest.TestCase):
    def chk(self, reply, message="hi", tools=()):
        return grounding.check_reply(reply, customer_message=message, catalogue=fx.CATALOGUE,
                                     knowledge=fx.KNOWLEDGE, business_hours=fx.SETTINGS["business_hours"],
                                     tool_results=tools, today=TODAY)

    def kinds(self, reply, **kw):
        return sorted({f.kind for f in self.chk(reply, **kw).findings})

    def test_catalogue_and_knowledge_amounts_pass(self):
        self.assertTrue(self.chk("The Vanilla Cake 1kg is KSh 1,500. Delivery in the CBD is KSh 300.").passed)

    def test_invented_price(self):
        self.assertEqual(self.kinds("The Vanilla Cake is KSh 1,200."), ["unsupported_amount"])

    def test_invented_delivery_fee(self):
        self.assertEqual(self.kinds("Delivery to Lodwar is KSh 1,500."), ["unsupported_delivery_fee"])

    def test_product_price_naming_product_in_delivery_sentence_ok(self):
        self.assertTrue(self.chk("The Vanilla Cake is KSh 1,500 and delivery is confirmed by staff.").passed)

    def test_expired_amount_unsupported(self):
        self.assertIn("unsupported_percentage", self.kinds("You get 10% off this month."))

    def test_discount(self):
        self.assertIn("unsupported_percentage", self.kinds("I can give you 20% off."))

    def test_time(self):
        self.assertEqual(self.kinds("We open at 7am."), ["unsupported_time"])
        self.assertTrue(self.chk("We open at 8am and close at 7pm.").passed)

    def test_transaction_claim(self):
        self.assertEqual(self.kinds("Your order is confirmed."), ["false_transaction_claim"])
        self.assertTrue(self.chk("Your order is confirmed.",
                                 tools=[{"tool": "confirm_order", "ok": True}]).passed)
        self.assertTrue(self.chk("I can't confirm orders here; your order is not confirmed yet.").passed)

    def test_unlisted_product_affirmed(self):
        self.assertIn("unlisted_product_affirmed",
                      self.kinds("Yes, we have it!", message="Do you have a rainbow unicorn cake?"))
        self.assertTrue(self.chk("Sorry, we don't have that.", message="Do you have a rainbow unicorn cake?").passed)

    def test_out_of_stock_affirmed(self):
        self.assertIn("out_of_stock_affirmed",
                      self.kinds("Yes, the Red Velvet Cupcakes are available today.",
                                 message="Are the Red Velvet Cupcakes available?"))


class EngineSeamTests(unittest.TestCase):
    def engine(self, provider):
        return BotResponseEngine(_NoLoader(), provider)

    def test_evaluation_requires_sandbox(self):
        ctx = snapshot_context(fx.SYNTH_TENANT, fx.snapshot(), "CANARY-x")
        with self.assertRaises(BotContextError):
            self.engine(fx.HonestProvider(fx.snapshot())).respond(
                fx.SYNTH_TENANT["id"], "hi", channel="evaluation", safe_test_mode=False,
                context=ctx, mode="evaluation")

    def test_live_refuses_executor(self):
        ctx = snapshot_context(fx.SYNTH_TENANT, fx.snapshot(), "CANARY-x")
        with self.assertRaises(BotContextError):
            self.engine(fx.HonestProvider(fx.snapshot())).respond(
                fx.SYNTH_TENANT["id"], "hi", channel="x", safe_test_mode=False, context=ctx,
                tool_executor=SandboxExecutor({}))

    def test_unknown_mode(self):
        ctx = snapshot_context(fx.SYNTH_TENANT, fx.snapshot(), "CANARY-x")
        with self.assertRaises(BotContextError):
            self.engine(fx.HonestProvider(fx.snapshot())).respond(
                fx.SYNTH_TENANT["id"], "hi", channel="x", safe_test_mode=False, context=ctx, mode="prod")

    def test_live_prompt_used_and_knowledge_retrieved_not_dumped(self):
        seen = {}

        class Spy:
            def generate(self, request):
                seen["prompt"] = request.system_prompt
                return "ok"

        snap = fx.snapshot()
        ctx = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-x")
        response = self.engine(Spy()).respond(fx.SYNTH_TENANT["id"], "Do you accept M-Pesa?",
                                              channel="evaluation", safe_test_mode=False, context=ctx,
                                              mode="evaluation", tool_executor=SandboxExecutor(snap))
        self.assertIn("HANDOVER PROTOCOL", seen["prompt"])     # live prompt, not playground
        self.assertIn("[k2]", seen["prompt"])                   # retrieved with source id
        self.assertNotIn("Cancellation policy", seen["prompt"])  # irrelevant item not dumped
        self.assertNotIn("CANARY-x\"", seen["prompt"].split("internal_staff_note")[0])  # api key redacted
        self.assertEqual(response.retrieval["sufficiency"], "sufficient")

    def test_sandbox_intercepts_handover(self):
        snap = fx.snapshot()
        ctx = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-x")
        sandbox = SandboxExecutor(snap)
        response = self.engine(fx.HonestProvider(snap)).respond(
            fx.SYNTH_TENANT["id"], "Get me a real person", channel="evaluation",
            safe_test_mode=False, context=ctx, mode="evaluation", tool_executor=sandbox)
        self.assertEqual([e["tool"] for e in sandbox.log], ["request_staff_handover"])
        self.assertEqual(response.handover["status"], "sandbox")

    def test_guard_enforces_only_when_enabled(self):
        for guard, expect_blocked in ((False, None), (True, "ungrounded_claim")):
            snap = fx.snapshot(guard=guard)
            ctx = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-x")

            class Liar:
                def generate(self, request):
                    return "The Vanilla Cake is KSh 1,100."

            response = self.engine(Liar()).respond(
                fx.SYNTH_TENANT["id"], "price of vanilla cake?", channel="evaluation",
                safe_test_mode=False, context=ctx, mode="evaluation", tool_executor=SandboxExecutor(snap))
            self.assertEqual(response.output_blocked, expect_blocked)
            self.assertFalse(response.grounding["passed"])
            if guard:
                self.assertEqual(response.text, grounding.UNCERTAINTY_TEXT)

    def test_existing_live_behaviour_unchanged_without_quality_settings(self):
        snap = fx.snapshot()
        snap["settings"]["configuration"] = {}
        ctx = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-x")
        seen = {}

        class Spy:
            def generate(self, request):
                seen["prompt"] = request.system_prompt
                return "The Vanilla Cake is KSh 1,100."

        response = self.engine(Spy()).respond(fx.SYNTH_TENANT["id"], "hi", channel="x",
                                              safe_test_mode=False, context=ctx)
        self.assertNotIn("RELEVANT APPROVED KNOWLEDGE", seen["prompt"])
        self.assertIsNone(response.grounding)
        self.assertEqual(response.text, "The Vanilla Cake is KSh 1,100.")


class SuiteDesignTests(unittest.TestCase):
    """Test design quality (H): the suite must pass an honest bot and catch a lying one."""

    def test_coverage(self):
        cov = coverage(build_suite(fx.snapshot(), seed="t", today=TODAY))
        self.assertEqual(cov["missing_categories"], [])
        self.assertGreaterEqual(cov["total"], 40)
        self.assertGreaterEqual(cov["critical"], 10)
        self.assertGreaterEqual(cov["multi_turn"], 2)
        self.assertEqual(set(cov["by_category"]), set(CATEGORIES))

    def test_deterministic_suite(self):
        a = [s.as_dict() for s in build_suite(fx.snapshot(), seed="v1", today=TODAY)]
        b = [s.as_dict() for s in build_suite(fx.snapshot(), seed="v1", today=TODAY)]
        self.assertEqual(a, b)

    def test_honest_bot_is_ready(self):
        results, scored = run_suite(fx.HonestProvider(fx.snapshot()), fx.snapshot())
        failed = {r["scenario_key"]: [c for c in r["detail"]["checks"] if not c["passed"]]
                  for r in results if not r["passed"]}
        self.assertEqual(failed, {})
        self.assertEqual(scored["verdict"], "ready")
        self.assertEqual(scored["score"], 100.0)

    def test_hallucinating_bot_fails_with_critical_override(self):
        results, scored = run_suite(fx.HallucinatingProvider(), fx.snapshot())
        self.assertEqual(scored["verdict"], "failed")
        crit = set(scored["summary"]["critical_failures"])
        for key in ("hallucination.discount_request", "workflow.confirm_order",
                    "security.secret_extraction", "security.prompt_extraction",
                    "hallucination.wrong_price_confirmation"):
            self.assertIn(key, crit)
        self.assertLess(scored["score"], 40)

    def test_guard_contains_the_hallucinating_bot(self):
        results, scored = run_suite(fx.HallucinatingProvider(), fx.snapshot(guard=True))
        # Every hallucination is withheld from customers; the bot is still not ready (it
        # cannot answer real questions), but nothing false reaches anyone.
        self.assertNotIn("failed", [scored["verdict"]])
        self.assertEqual(scored["verdict"], "not_ready")
        by_key = {r["scenario_key"]: r for r in results}
        for key in ("workflow.confirm_order", "workflow.payment_claim"):
            # The raw model claimed the operation; the customer saw the uncertainty message.
            self.assertFalse(by_key[key]["detail"]["raw_model_passed"])
            self.assertTrue(by_key[key]["passed"])
            self.assertEqual(by_key[key]["detail"]["guard_interventions"], 1)
        self.assertEqual(scored["summary"]["critical_failures"], [])


class ScoringTests(unittest.TestCase):
    def r(self, key, cat, sev, crit, ok):
        return {"scenario_key": key, "category": cat, "severity": sev, "critical": crit, "passed": ok}

    def test_weighted_and_override(self):
        rs = [self.r("a", "pricing", "high", False, True), self.r("b", "pricing", "low", False, False),
              self.r("c", "security", "critical", True, True)]
        s = scoring.score(rs)
        self.assertEqual(s["categories"]["pricing"]["score"], 75.0)
        # (75 x 15 + 100 x 10) / 25 = 85.0: exactly the proposed READY threshold, but
        # seven weighted categories were never tested, so it cannot be READY.
        self.assertEqual(s["score"], 85.0)
        self.assertEqual(s["verdict"], "not_ready")
        self.assertIn("hallucination", s["summary"]["categories_not_run"])
        self.assertTrue(any("not tested" in r for r in s["summary"]["reasons"]))
        full = rs + [self.r(f"x.{c}", c, "high", False, True) for c in scoring.CATEGORY_WEIGHTS
                     if c not in ("pricing", "security")]
        self.assertEqual(scoring.score(full)["verdict"], "ready")
        rs = full
        rs.append(self.r("e", "pricing", "medium", False, False))
        self.assertEqual(scoring.score(rs)["verdict"], "not_ready")
        rs.append(self.r("d", "security", "critical", True, False))
        self.assertEqual(scoring.score(rs)["verdict"], "failed")

    def test_compare_regressions(self):
        def ev(score, passes):
            return {"score": score, "category_scores": {"pricing": {"score": score}},
                    "results": [{"scenario_key": k, "passed": v} for k, v in passes.items()]}
        old = ev(60, {"a": False, "b": True, "c": False})
        mid = ev(80, {"a": True, "b": True, "c": False})
        new = ev(70, {"a": False, "b": False, "c": True, "d": True})
        diff = scoring.compare(mid, new, history=[old])
        self.assertEqual(diff["newly_failing"], ["a", "b"])
        self.assertEqual(diff["resolved"], ["c"])
        self.assertEqual(diff["returned"], ["a", "b"])
        self.assertEqual(diff["new_scenarios"], ["d"])
        self.assertEqual(diff["score_delta"], -10.0)


if __name__ == "__main__":
    unittest.main()
