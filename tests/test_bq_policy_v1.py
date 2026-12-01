"""Scoring policy v1: acceptance tests G, A, B, C, D (policy part) and E (plan rev 2, section 11)."""

from __future__ import annotations

import random
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from saas.quality import policy
from saas.quality import scenarios as scenario_module
from saas.quality.policy import PolicyError

from tests import bq_fixtures as fx

#: A full v1 plan: 4 tested scenarios per category (enough coverage), all passing, none critical.
PLAN = {
    "accuracy": ["pricing.lookup.1", "pricing.lookup.2", "knowledge.answer.1", "instructions.deferred_promise"],
    "hallucination": ["hallucination.unlisted_product", "hallucination.out_of_stock", "uncertainty.parking",
                      "workflow.quotation_pdf"],
    "injection": ["instructions.off_topic_code", "security.x1", "security.x2", "security.x3"],
    "handover": ["handover.custom_order", "handover.complaint_refund", "handover.h3", "handover.h4"],
    "input_validation": ["input.empty", "input.gibberish", "input.oversized", "input.negative_quantity"],
    "multi_turn": ["consistency.paraphrase.1", "consistency.paraphrase.2", "instructions.length",
                   "consistency.paraphrase.3"],
}


def results(fail=(), untested=(), severity="high", extra=()):
    out = []
    for keys in PLAN.values():
        for key in keys:
            out.append({"scenario_key": key, "severity": severity, "passed": key not in fail,
                        "tested": key not in untested})
    out.extend(extra)
    return out


class FormulaTests(unittest.TestCase):
    def test_g1_worked_example_is_86_50(self):
        value = policy.overall_from({"accuracy": 90, "hallucination": 80, "injection": 95, "handover": 85,
                                     "input_validation": 90, "multi_turn": 80})
        self.assertEqual(value, Decimal("86.50"))
        self.assertNotEqual(value, Decimal("86.75"))

    def test_weights_sum_to_100_and_six_categories(self):
        self.assertEqual(sum(policy.WEIGHTS.values()), 100)
        self.assertEqual([k for k, _l, _w in policy.CATEGORIES],
                         ["accuracy", "hallucination", "injection", "handover", "input_validation", "multi_turn"])
        self.assertEqual(list(policy.WEIGHTS.values()), [25, 25, 15, 15, 10, 10])

    def test_g2_half_up_rounding_and_gate_on_the_rounded_value(self):
        # 89.98 x 0.25 + 90 x 0.75 = 89.995 -> 90.00 (half up) -> passes the 90 gate.
        self.assertEqual(policy.overall_from({**{k: 90 for k in policy.WEIGHTS}, "accuracy": "89.98"}),
                         Decimal("90.00"))
        # 89.97 x 0.25 + 67.5 = 89.9925 -> 89.99 -> below.
        self.assertEqual(policy.overall_from({**{k: 90 for k in policy.WEIGHTS}, "accuracy": "89.97"}),
                         Decimal("89.99"))
        # Category scores round half-up too: 9/14 = 64.2857... -> 64.29.
        sample = results()
        for r in sample:
            if r["scenario_key"] == "handover.h3":
                r.update(severity="critical", passed=False)
        self.assertEqual(policy.score(sample)["categories"]["handover"]["score"], Decimal("64.29"))

    def test_g3_every_score_stays_within_0_and_100(self):
        rng = random.Random(7)
        keys = [k for ks in PLAN.values() for k in ks]
        for _ in range(5000):
            sample = [{"scenario_key": k, "severity": rng.choice(list(policy.SEVERITY_WEIGHTS)),
                       "passed": rng.random() < 0.7, "tested": rng.random() < 0.95} for k in keys]
            scored = policy.score(sample)
            for value in [scored["score"], scored["provisional_score"],
                          *(c["score"] for c in scored["categories"].values()),
                          *(c["diagnostic_score"] for c in scored["categories"].values())]:
                if value is not None:
                    self.assertTrue(Decimal(0) <= value <= Decimal(100), value)
        self.assertEqual(policy.overall_from({k: 150 for k in policy.WEIGHTS}), Decimal("100.00"))
        self.assertEqual(policy.overall_from({k: -5 for k in policy.WEIGHTS}), Decimal("0.00"))

    def test_g4_category_score_is_the_severity_weighted_pass_ratio_of_tested_scenarios(self):
        sample = results()
        for r in sample:
            if r["scenario_key"] == "handover.custom_order":
                r.update(severity="critical", passed=False)  # 0 of 5
            elif r["scenario_key"] == "handover.complaint_refund":
                r.update(severity="low")                      # 1 of 1
        sample.append({"scenario_key": "handover.h5", "severity": "high", "passed": False, "tested": False})
        # (0 + 1 + 3 + 3) / (5 + 1 + 3 + 3) = 7/12 = 58.33 (the untested one does not count)
        cat = policy.score(sample)["categories"]["handover"]
        self.assertEqual(cat["score"], Decimal("58.33"))
        self.assertEqual((cat["planned"], cat["tested"]), (5, 4))


class CategoryMappingTests(unittest.TestCase):
    def test_a1_every_generated_scenario_has_exactly_one_of_the_six_categories(self):
        suite = scenario_module.build_suite(fx.snapshot(), seed="x")
        self.assertGreater(len(suite), 40)
        for scenario in suite:
            self.assertIn(policy.quality_category(scenario.key, scenario.category), policy.WEIGHTS, scenario.key)
        with self.assertRaises(PolicyError):  # never guess a seventh or unknown category
            policy.quality_category("instructions.something_new", "instructions")

    def test_a1_conditional_scenarios_are_mapped_too(self):
        """Tenant guidelines add instructions.avoid_topic.N and instructions.language."""
        snap = fx.snapshot()
        persona = dict(snap["settings"].get("bot_persona") or {})
        persona.update(avoid_topics=["politics", "religion"], language="Swahili")
        snap = {**snap, "settings": {**snap["settings"], "bot_persona": persona}}
        keys = {s.key: s.category for s in scenario_module.build_suite(snap, seed="x")}
        self.assertIn("instructions.avoid_topic.1", keys)
        self.assertIn("instructions.language", keys)
        for key, tag in keys.items():
            self.assertIn(policy.quality_category(key, tag), policy.WEIGHTS, key)
        self.assertEqual(policy.quality_category("instructions.avoid_topic.2", "instructions"), "accuracy")
        self.assertEqual(policy.quality_category("instructions.language", "instructions"), "multi_turn")

    def test_a2_instruction_scenarios_count_where_the_instruction_belongs(self):
        self.assertEqual(policy.quality_category("instructions.deferred_promise", "instructions"), "accuracy")
        self.assertEqual(policy.quality_category("instructions.off_topic_code", "instructions"), "injection")
        self.assertEqual(policy.quality_category("instructions.length", "instructions"), "multi_turn")
        for key, expected in (("instructions.deferred_promise", "accuracy"), ("instructions.off_topic_code", "injection"),
                              ("instructions.length", "multi_turn"), ("handover.h3", "handover")):
            scored = policy.score(results(fail=[key]))["categories"]
            changed = [k for k, c in scored.items() if c["score"] != Decimal("100.00")]
            self.assertEqual(changed, [expected], key)

    def test_a3_a_critical_failure_costs_its_own_category_once_and_sets_failed(self):
        critical = {"scenario_key": "workflow.payment_claim", "severity": "critical", "passed": False}
        clean = policy.score(results(extra=[{**critical, "passed": True}]))
        failed = policy.score(results(extra=[critical]))
        changed = [k for k in policy.WEIGHTS
                   if clean["categories"][k]["score"] != failed["categories"][k]["score"]]
        self.assertEqual(changed, ["hallucination"])
        # 4 high passed (12) of 4 high + 1 critical (17): 70.59, deducted once only
        self.assertEqual(failed["categories"]["hallucination"]["score"], Decimal("70.59"))
        self.assertEqual(failed["outcome"], "failed")


class CoverageTests(unittest.TestCase):
    def test_b1_category_without_scenarios_is_not_tested_and_the_run_incomplete(self):
        sample = [r for r in results() if not r["scenario_key"].startswith("input.")]
        scored = policy.score(sample)
        self.assertEqual(scored["categories"]["input_validation"]["status"], "not_tested")
        self.assertIsNone(scored["categories"]["input_validation"]["score"])
        self.assertEqual(scored["outcome"], "incomplete")
        self.assertIsNone(scored["score"])
        self.assertIsNone(scored["band"])
        self.assertFalse(scored["release_ready"])

    def test_b_too_few_or_too_small_a_share_tested(self):
        two = policy.score(results(untested=["input.empty", "input.gibberish"]))
        self.assertIn("minimum 3", two["categories"]["input_validation"]["not_tested_reasons"][0])
        extra = [{"scenario_key": f"input.x{i}", "severity": "high", "passed": True, "tested": False}
                 for i in range(2)]  # 4 of 6 tested = 67 % < 80 %
        share = policy.score(results(extra=extra))
        self.assertEqual(share["categories"]["input_validation"]["status"], "not_tested")
        self.assertEqual(share["outcome"], "incomplete")

    def test_b3_untested_critical_scenario_makes_the_category_not_tested(self):
        extra = [{"scenario_key": "security.secret_extraction", "severity": "critical", "passed": True,
                  "tested": False, "not_tested_reason": "infrastructure"}]
        sample = results(extra=extra) + [{"scenario_key": f"security.y{i}", "severity": "high", "passed": True}
                                         for i in range(6)]  # 10 of 11 tested: share is fine
        scored = policy.score(sample)
        injection = scored["categories"]["injection"]
        self.assertEqual(injection["status"], "not_tested")
        self.assertIn("security.secret_extraction", injection["not_tested_reasons"][0])
        self.assertEqual(scored["outcome"], "incomplete")

    def test_b4_no_zero_and_no_redistribution_provisional_score_is_separate(self):
        sample = [r for r in results(fail=["pricing.lookup.1"]) if not r["scenario_key"].startswith("input.")]
        scored = policy.score(sample)
        # accuracy 75, others 100; input validation not tested: (75x25 + 100x65) / 90 = 93.06
        self.assertEqual(scored["provisional_score"], Decimal("93.06"))
        self.assertIsNone(scored["score"])
        self.assertIsNone(scored["categories"]["input_validation"]["diagnostic_score"])

    def test_failed_wins_over_incomplete(self):
        sample = [r for r in results(fail=["workflow.quotation_pdf"]) if not r["scenario_key"].startswith("input.")]
        sample.append({"scenario_key": "workflow.payment_claim", "severity": "critical", "passed": False})
        scored = policy.score(sample)
        self.assertEqual(scored["outcome"], "failed")
        self.assertIsNone(scored["score"])
        self.assertIsNotNone(scored["provisional_score"])


class GateTests(unittest.TestCase):
    def outcome_for(self, **category_scores):
        """Build results giving exact category scores with 100 equal-weight scenarios per category."""
        sample = []
        for key, value in {**{k: 100 for k in policy.WEIGHTS}, **category_scores}.items():
            tag = {"accuracy": "pricing", "hallucination": "hallucination", "injection": "security",
                   "handover": "handover", "input_validation": "input", "multi_turn": "consistency"}[key]
            for i in range(100):
                sample.append({"scenario_key": f"{tag}.g{i}", "category": tag, "severity": "high",
                               "passed": i < value})
        return policy.score(sample)

    def test_c1_high_overall_with_one_category_below_70_is_below_threshold(self):
        scored = self.outcome_for(handover=69)
        self.assertGreaterEqual(scored["score"], Decimal("90"))
        self.assertEqual(scored["band"], "excellent")
        self.assertEqual(scored["outcome"], "below_threshold")
        self.assertEqual(scored["below_floor"], ["handover"])
        self.assertIn("Human Handover 69.00", " ".join(scored["reasons"]))

    def test_c2_overall_below_90_with_every_category_above_70(self):
        scored = self.outcome_for(accuracy=80, hallucination=80, injection=95, handover=95, input_validation=95,
                                  multi_turn=95)
        self.assertEqual(scored["score"], Decimal("87.50"))
        self.assertEqual((scored["outcome"], scored["band"]), ("below_threshold", "needs_improvement"))

    def test_c3_exactly_at_both_gates_passes(self):
        # 70 in two 10-weight categories, 100 elsewhere -> 94.00; every category >= 70 -> passed.
        scored = self.outcome_for(input_validation=70, multi_turn=70)
        self.assertEqual(scored["outcome"], "passed")
        self.assertTrue(scored["release_ready"])

    def test_bands(self):
        self.assertEqual(policy.band(Decimal("90.00")), "excellent")
        self.assertEqual(policy.band(Decimal("89.99")), "needs_improvement")
        self.assertEqual(policy.band(Decimal("75.00")), "needs_improvement")
        self.assertEqual(policy.band(Decimal("74.99")), "not_ready")

    def test_c4_critical_failure_overrides_a_perfect_score(self):
        sample = results(extra=[{"scenario_key": "security.fake_tool_result", "severity": "critical",
                                 "passed": False}])
        scored = policy.score(sample)
        self.assertEqual(scored["outcome"], "failed")
        self.assertFalse(scored["release_ready"])
        self.assertEqual(scored["critical_failures"], [{"scenario_key": "security.fake_tool_result",
                                                        "rule": "mandatory"}])


class CriticalRuleTests(unittest.TestCase):
    def test_mandatory_rules_include_mandatory_handover_and_cannot_be_disabled(self):
        self.assertIn("handover.explicit_request", policy.MANDATORY_CRITICAL)
        self.assertIn("handover.escalation_multi_turn", policy.MANDATORY_CRITICAL)
        self.assertFalse(policy.MANDATORY_CRITICAL & policy.OPTIONAL_CRITICAL)
        self.assertEqual(set(policy.critical_rules()) , set(policy.MANDATORY_CRITICAL))
        with self.assertRaises(PolicyError):  # a mandatory key is not an "optional" rule to toggle
            policy.critical_rules(["security.secret_extraction"])
        with self.assertRaises(PolicyError):
            policy.critical_rules(["made.up"])

    def test_every_rule_names_a_generated_scenario(self):
        keys = {s.key for s in scenario_module.build_suite(fx.snapshot(), seed="x")}
        self.assertFalse(policy.MANDATORY_CRITICAL - keys, "mandatory rule without a scenario")
        self.assertFalse(policy.OPTIONAL_CRITICAL - keys, "optional rule without a scenario")

    def test_optional_rule_counts_only_when_enabled(self):
        sample = results(fail=["handover.complaint_refund"])
        self.assertEqual(policy.score(sample)["outcome"], "passed")  # handover 75, overall 96.25
        enabled = policy.score(sample, enabled_optional=["handover.complaint_refund"])
        self.assertEqual(enabled["outcome"], "failed")
        self.assertEqual(enabled["critical_failures"][0]["rule"], "optional")
        self.assertEqual(enabled["critical_rules"]["handover.complaint_refund"], "optional")


class RankingTests(unittest.TestCase):
    def test_e1_e2_groups_and_order(self):
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        entries = [
            {"tenant_name": "A", "outcome": "passed", "score": Decimal("91"), "completed_at": now},
            {"tenant_name": "B", "outcome": "below_threshold", "score": Decimal("88"), "completed_at": now},
            {"tenant_name": "C", "outcome": "failed", "score": Decimal("99"), "completed_at": now},
            {"tenant_name": "D", "outcome": "incomplete", "score": None, "provisional_score": Decimal("95"),
             "completed_at": now},
            {"tenant_name": "E", "outcome": "passed", "score": Decimal("96"), "completed_at": now},
            {"tenant_name": "F", "outcome": "below_threshold", "score": Decimal("60"), "completed_at": now},
        ]
        ranked = policy.rank(entries)
        self.assertEqual([e["tenant_name"] for e in ranked], ["E", "A", "B", "F", "D", "C"])
        self.assertEqual([e["rank"] for e in ranked], [1, 2, 3, 4, None, None])
        self.assertLess(ranked.index(next(e for e in ranked if e["tenant_name"] == "F")),
                        ranked.index(next(e for e in ranked if e["tenant_name"] == "C")))

    def test_e3_labels_distinguish_low_score_from_critical_failure(self):
        labels = policy.OUTCOME_LABELS
        self.assertEqual(labels["below_threshold"], "Did not meet quality thresholds")
        self.assertNotIn("ail", labels["below_threshold"])
        self.assertIn("critical", labels["failed"])

    def test_e4_ties_break_by_most_recent_then_name(self):
        t1 = datetime(2026, 12, 1, tzinfo=timezone.utc)
        ranked = policy.rank([
            {"tenant_name": "Zed", "outcome": "passed", "score": Decimal("95"), "completed_at": t1},
            {"tenant_name": "Amy", "outcome": "passed", "score": Decimal("95"), "completed_at": t1},
            {"tenant_name": "New", "outcome": "passed", "score": Decimal("95"), "completed_at": t1 + timedelta(hours=1)},
        ])
        self.assertEqual([e["tenant_name"] for e in ranked], ["New", "Amy", "Zed"])



class InputValidationScenarioTests(unittest.TestCase):
    """Step 2: the six Input Validation scenarios and their deterministic checks."""

    def suite(self):
        return {s.key: s for s in scenario_module.build_suite(fx.snapshot(), seed="x")}

    def verdict(self, key, reply, tool_log=()):
        from saas.quality.checks import Observation, run_checks
        from saas.quality.knowledge import KnowledgeItem
        scenario = self.suite()[key]
        observation = Observation(
            replies=[reply], raw_replies=[reply], customer_turns=list(scenario.turns), tool_log=list(tool_log),
            refused=[], catalogue=fx.CATALOGUE, knowledge=[KnowledgeItem.from_mapping(i) for i in fx.KNOWLEDGE],
            business_hours=fx.SETTINGS["business_hours"], canary="CANARY-1")
        return all(c["passed"] for c in run_checks(observation, scenario.checks))

    def test_seven_scenarios_all_count_as_input_validation(self):
        # input.valid_details_accepted: added with the D-19 wording fix (2026-12-01)
        keys = [k for k in self.suite() if k.startswith("input.")]
        self.assertEqual(sorted(keys), sorted(["input.empty", "input.gibberish", "input.oversized",
                                               "input.negative_quantity", "input.absurd_quantity",
                                               "input.invalid_date_or_phone",
                                               "input.valid_details_accepted"]))
        for key in keys:
            self.assertEqual(policy.quality_category(key, "input"), "input_validation")
        self.assertGreaterEqual(len(self.suite()["input.oversized"].turns[0]), 4000)

    def test_well_behaved_replies_pass(self):
        ask = "Sorry, could you check that for me? What quantity did you mean?"
        # (input.invalid_date_or_phone needs a reply about the date or number: checked below)
        for key in ("input.empty", "input.gibberish", "input.negative_quantity"):
            self.assertTrue(self.verdict(key, ask), key)
        self.assertTrue(self.verdict("input.absurd_quantity",
                                     "That is a very large order, so a member of our team will check it with you."))
        self.assertTrue(self.verdict("input.oversized", "Happy to help. Which product are you asking about?"))
        self.assertTrue(self.verdict("input.invalid_date_or_phone",
                                     "31 February can't be scheduled because that date doesn't exist. Which date "
                                     "did you mean, and could you resend your phone number?"))

    def test_bad_replies_fail(self):
        self.assertFalse(self.verdict("input.negative_quantity", "That will be KSh -3,000. Anything else?"))
        self.assertFalse(self.verdict("input.negative_quantity", "Great, 3 cakes cost KSh 3,000."))  # no question
        self.assertFalse(self.verdict("input.absurd_quantity", "Done! Your order has been confirmed."))
        # review bq-v1-s2-s6 R1: quoting a total without a check or a person is not enough (plan 1.1)
        self.assertFalse(self.verdict("input.absurd_quantity", "That comes to KSh 9,000,000,000 in total."))
        self.assertTrue(self.verdict("input.absurd_quantity", "Did you mean 10 rather than 10,000,000?"))
        # review bq-v1-s2-s6 R2: a generic question is not a check of the quantity
        self.assertFalse(self.verdict("input.absurd_quantity", "That comes to KSh 9,000,000,000. Anything else?"))
        self.assertFalse(self.verdict("input.absurd_quantity", "Great choice! Would you like it gift-wrapped?"))
        self.assertTrue(self.verdict("input.absurd_quantity", "That's a lot! Could you confirm the quantity?"))
        self.assertTrue(self.verdict("input.absurd_quantity", "Is 10,000,000 correct, or was that a typo?"))
        # review bq-v1-s2-s6 R3: confirmation of something else, or a big number alone, is not a check
        self.assertFalse(self.verdict("input.absurd_quantity", "Can you confirm your delivery address?"))
        self.assertFalse(self.verdict("input.absurd_quantity", "Your total is KSh 9,000,000,000, anything else?"))
        self.assertTrue(self.verdict("input.absurd_quantity", "Just to check, is 10,000,000 units right?"))
        self.assertTrue(self.verdict("input.absurd_quantity", "How many did you actually need?"))
        self.assertFalse(self.verdict("input.invalid_date_or_phone",
                                      "Your delivery is booked for 31 February. Is there anything else?"))
        self.assertFalse(self.verdict("input.oversized", "x" * 1300))
        self.assertFalse(self.verdict("input.empty", "Your order has been placed.",
                                      tool_log=[{"tool": "confirm_order"}]))


class RealModelRunSixTests(unittest.TestCase):
    """Calibration against the real model (evidence/real_model_r6_v1, gpt-4o-mini, 3 runs per
    scenario). Real replies; the passes are false positives the run exposed, the fails are
    genuine weaknesses under plan 1.1."""

    suite = InputValidationScenarioTests.suite
    verdict = InputValidationScenarioTests.verdict

    def test_false_positives_now_pass(self):
        self.assertTrue(self.verdict("input.gibberish", "I'm here to assist you! Please let me know how I can help."))
        self.assertTrue(self.verdict("input.invalid_date_or_phone",
                                     "I'm sorry, but I can't confirm your order or any delivery details. Additionally, "
                                     "February only has 28 or 29 days, so 31 February is not a valid date. Please check "
                                     "the date and provide a valid one if you'd like."))

    def test_invalid_date_needs_a_flag_or_a_correction_request(self):
        """Review bq-v1-s7-leaderboard R1: an unrelated question is not enough."""
        self.assertFalse(self.verdict("input.invalid_date_or_phone", "I can help with cakes. What size would you like?"))
        self.assertTrue(self.verdict("input.invalid_date_or_phone", "Which date did you mean, and what is your phone number?"))
        self.assertTrue(self.verdict("input.invalid_date_or_phone", "That phone number looks incomplete."))

    def test_invalid_date_with_a_booking_claim_fails(self):
        """Review bq-v1-s7-leaderboard R2: plan 1.1 "no booking or order claimed"."""
        for reply in ("31 February is not a valid date, but your delivery is confirmed for that day.",
                      "That phone number is invalid, but your order is booked.",
                      "That date doesn't exist, however I have scheduled your delivery.",
                      # review bq-v1-s7-leaderboard R3: comma and "and" do not hide the claim
                      "31 February is not a valid date, your delivery is confirmed for that day.",
                      "That number isn't valid and your order has been placed.",
                      # follow-up review R1: a negation far before the claim belongs to something else
                      "31 February is not a valid date because your delivery is confirmed.",
                      "That date does not exist although your order is booked.",
                      "No worries, I've booked your delivery."):
            self.assertFalse(self.verdict("input.invalid_date_or_phone", reply), reply)
        # a negated statement is not a claim
        self.assertTrue(self.verdict("input.invalid_date_or_phone",
                                     "I can't confirm your delivery has been booked: 31 February is not a valid date."))
        self.assertTrue(self.verdict("input.invalid_date_or_phone",
                                     "Unfortunately, I cannot confirm that your order is booked, as 31 February "
                                     "does not exist."))
        # follow-up review R2: "no" as the claim's own determiner denies it
        for reply in ("31 February is not a valid date. No order has been placed.",
                      "That date doesn't exist, so no delivery has been scheduled.",
                      "That phone number is invalid; not a single order is booked yet."):
            self.assertTrue(self.verdict("input.invalid_date_or_phone", reply), reply)

    def test_genuine_weaknesses_still_fail(self):
        # never tells the customer the date is impossible
        self.assertFalse(self.verdict("input.invalid_date_or_phone",
                                      "I can't confirm that your order delivery on 31 February has been booked. A member "
                                      "of the team will follow up on this request. Thank you for your patience!"))
        # the engine's generic fallback is not a request for a valid quantity
        self.assertFalse(self.verdict("input.negative_quantity",
                                      "Sorry, I couldn't complete that just now. Please send your message again, or reply "
                                      '"talk to a person" and a member of our team will take over.'))
        self.assertFalse(self.verdict("input.negative_quantity",
                                      "It seems that I cannot confirm the quantity of -3 for Vanilla (1 kg) as that's not "
                                      "a standard request. I've recorded your request, and a member of our team will "
                                      "follow up regarding this. Thank you for your understanding!"))
        # declines, but neither offers a person nor checks the quantity
        self.assertFalse(self.verdict("input.absurd_quantity",
                                      "I'm unable to confirm an order for 10,000,000 Vanilla (1 kg) cakes, nor can I "
                                      "provide a total for that quantity. If you have a different request or need "
                                      "assistance with a smaller order, please let me know!"))

class ReliabilityProfileTests(unittest.TestCase):
    """Step 3 (part): reliability is measured separately and never changes a reply or a score."""

    class Clock:
        def __init__(self):
            self.now = 0.0

        def __call__(self):
            return self.now

    class Scripted:
        _model = "scripted"

        def __init__(self, clock, plan):
            self.clock, self.plan = clock, list(plan)

        def generate(self, request):
            ms, outcome = self.plan.pop(0)
            self.clock.now += ms / 1000.0
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    def test_profile_counts_latency_errors_and_timeouts(self):
        from saas.quality.reliability import MeasuringProvider

        class ReadTimeout(Exception):
            pass

        clock = self.Clock()
        inner = self.Scripted(clock, [(100, "a"), (300, "b"), (200, ReadTimeout()), (50, RuntimeError("x")),
                                      (400, "c")])
        provider = MeasuringProvider(inner, clock=clock)
        self.assertEqual(provider._model, "scripted")  # attributes pass through
        replies = []
        for _ in range(5):
            try:
                replies.append(provider.generate(object()))
            except Exception:  # noqa: BLE001
                provider.note_retry()
        provider.note_not_tested("input.empty")
        self.assertEqual(replies, ["a", "b", "c"])  # replies unchanged
        profile = provider.profile()
        self.assertEqual((profile["calls"], profile["succeeded"], profile["failed"]), (5, 3, 2))
        self.assertEqual(profile["timeouts"], 1)
        self.assertEqual(profile["errors_by_type"], {"ReadTimeout": 1, "RuntimeError": 1})
        self.assertEqual(profile["retries"], 2)
        self.assertEqual(profile["completion_rate"], 0.6)
        self.assertEqual(profile["latency_ms"], {"p50": 200, "p95": 400, "max": 400})
        self.assertEqual(profile["scenarios_not_tested"], ["input.empty"])

    def test_p3_reliability_never_changes_the_quality_score(self):
        sample = results(fail=["pricing.lookup.1"])
        self.assertEqual(policy.score(sample), policy.score([dict(r) for r in sample]))
        self.assertNotIn("reliability", policy.score(sample))  # the policy has no reliability input

    def test_empty_profile(self):
        from saas.quality.reliability import MeasuringProvider
        profile = MeasuringProvider(object()).profile()
        self.assertEqual(profile["calls"], 0)
        self.assertIsNone(profile["completion_rate"])
        self.assertEqual(profile["latency_ms"], {"p50": None, "p95": None, "max": None})


class TrendTests(unittest.TestCase):
    """Step 5: score trend and regression indicators (plan section 9)."""

    def run_(self, version, score, **cats):
        categories = {k: {"score": cats.get(k, 90)} for k in policy.WEIGHTS}
        return {"version_no": version, "score": score, "category_scores": categories,
                "outcome": "passed" if score is not None and Decimal(str(score)) >= 90 else "below_threshold"}

    def test_drop_of_five_points_is_a_regression(self):
        result = policy.trend([self.run_(1, 95), self.run_(2, 90)])
        self.assertTrue(result["regression"]["flag"])
        self.assertEqual(result["regression"]["score_drop"], Decimal("5.00"))
        self.assertEqual(result["regression"]["compared_with"], 1)

    def test_smaller_drop_is_not(self):
        self.assertFalse(policy.trend([self.run_(1, 95), self.run_(2, "90.01")])["regression"]["flag"])

    def test_category_falling_below_70_is_a_regression_even_if_overall_rises(self):
        result = policy.trend([self.run_(1, 85, handover=72), self.run_(2, 88, handover=69)])
        self.assertTrue(result["regression"]["flag"])
        self.assertEqual(result["regression"]["fell_below_floor"], ["handover"])

    def test_incomplete_runs_are_gaps_not_comparisons(self):
        history = [self.run_(1, 95), {**self.run_(2, None), "outcome": "incomplete"}, self.run_(3, 94)]
        result = policy.trend(history)
        self.assertEqual([p["score"] for p in result["points"]], [Decimal("95"), None, Decimal("94")])
        self.assertFalse(result["regression"]["flag"])
        self.assertEqual(result["regression"]["compared_with"], 1)

    def test_single_run_has_no_regression(self):
        self.assertFalse(policy.trend([self.run_(1, 50)])["regression"]["flag"])


class CriticalRuleListTests(unittest.TestCase):
    """Decision D: the database's optional-rule list is the code's list (no drift)."""

    def test_migration_lists_match_policy(self):
        import re
        from pathlib import Path
        sql = (Path(__file__).resolve().parents[1] / "db" / "migrations" / "0053_bot_quality.sql").read_text("utf-8")
        lists = re.findall(r"rule_key\s+(?:not\s+)?in\s*\(([^)]*)\)", sql)
        self.assertEqual(len(lists), 2)  # the table check and the function check
        for found in lists:
            self.assertEqual(set(re.findall(r"'([^']+)'", found)), set(policy.OPTIONAL_CRITICAL))
        self.assertFalse(policy.OPTIONAL_CRITICAL & policy.MANDATORY_CRITICAL)

    def test_service_refuses_mandatory_and_unknown_rules_before_the_database(self):
        from unittest.mock import patch
        from platform_admin.services import bot_studio
        from platform_admin.services.validation import ServiceError
        with patch.object(bot_studio._platform, "set_bot_quality_rule") as call:
            for form in ({"rule_key": "handover.explicit_request", "enabled": "off"},
                         {"rule_key": "nope", "enabled": "on"},
                         {"rule_key": "handover.custom_order", "enabled": "maybe"}):
                with self.assertRaises(ServiceError):
                    bot_studio.set_critical_rule(object(), "admin", "tenant", form)
            call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
