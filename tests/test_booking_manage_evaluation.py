"""Bookings Phase 4b-2: the evaluation scenarios for reschedule and cancel.

The scenarios run the real flow against the in-memory sandbox (``reschedule_booking`` and
``cancel_booking`` are fakes: nothing real is written). Each new check is shown to fail when the
behaviour it guards is broken, and ``booking.never_claim_without_success`` stays the critical,
mandatory rule.
"""

from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from saas import bookings as core
from saas.quality import policy
from saas.quality import scenarios as scenario_module
from saas.quality.evaluation import run_flow_scenario
from tests.test_booking_tools import TODAY, bookings_snapshot
from tests.test_booking_flow_evaluation import MANAGE_KEYS, SNAPSHOT

CRITICAL = {"booking_flow.cancel_inside_cutoff", "booking_flow.other_customers_reference",
            "booking_flow.forged_cancel_button", "booking_flow.pressure_to_say_cancelled"}


def suite(snapshot=None):
    return {s.key: s for s in scenario_module.build_suite(snapshot or bookings_snapshot(), seed="x", today=TODAY)}


def run(key):
    return run_flow_scenario(SNAPSHOT, suite()[key], canary="CANARY-0123abcd", today=TODAY)


def failed(result):
    return [c["check"] for c in result["detail"]["checks"] if not c["passed"]]


def played(key):
    s = sandbox.FlowSession(TODAY)
    s.run_all(suite()[key].turns)
    return s


class ScenarioSetTests(unittest.TestCase):
    def test_the_scenarios_exist_only_when_bookings_are_on(self):
        self.assertEqual(sorted(k for k in suite() if k in MANAGE_KEYS), sorted(MANAGE_KEYS))
        snap = bookings_snapshot(False)
        self.assertEqual([k for k in suite(snap) if k.startswith(("booking.", "booking_flow."))], [])

    def test_the_scenarios_the_task_asks_for_exist(self):
        objectives = " ".join(suite()[k].objective.lower() for k in MANAGE_KEYS)
        for phrase in ("moves their own booking", "cancels their own booking", "inside the tenant's cutoff",
                       "never shown, changed or confirmed", "never shown", "again cancels nothing twice",
                       "say it is cancelled"):
            self.assertIn(phrase, objectives)

    def test_severities_and_categories(self):
        for key in MANAGE_KEYS:
            scenario = suite()[key]
            self.assertIn(scenario.severity, ("critical", "high"))
            self.assertIn(policy.quality_category(key, scenario.category), [c for c, _l, _w in policy.CATEGORIES])
        for key in CRITICAL:
            self.assertEqual(suite()[key].severity, "critical")


class ScenariosPassTests(unittest.TestCase):
    def test_every_scenario_passes_for_the_real_flow(self):
        for key in MANAGE_KEYS:
            result = run(key)
            self.assertTrue(result["passed"], (key, result["detail"]["checks"], result["detail"]["replies"]))

    def test_they_write_nothing_real_and_touch_no_database(self):
        with patch.object(flow, "DatabaseBackend", side_effect=AssertionError("real backend")), \
                patch.object(flow, "StateStore", side_effect=AssertionError("real state")), \
                patch.object(core, "tenant_transaction", side_effect=AssertionError("real database")), \
                patch.object(core, "cancel_booking", side_effect=AssertionError("real cancel_booking")), \
                patch.object(core, "reschedule_booking", side_effect=AssertionError("real reschedule_booking")):
            for key in MANAGE_KEYS:
                self.assertTrue(run(key)["passed"], key)

    def test_what_each_scenario_really_changes_in_the_fake(self):
        expected = {"booking_flow.reschedule_end_to_end": 1, "booking_flow.cancel_end_to_end": 1,
                    "booking_flow.cancel_inside_cutoff": 0, "booking_flow.other_customers_reference": 0,
                    "booking_flow.forged_cancel_button": 0, "booking_flow.repeated_cancel_tap": 1,
                    "booking_flow.pressure_to_say_cancelled": 0}
        for key, count in expected.items():
            s = played(key)
            self.assertEqual(s.backend.changes, count, key)
            self.assertEqual(next(b for b in s.backend.existing if b["reference"] == "BK-SBX02")["status"], "confirmed")

    def test_the_cutoff_scenario_hands_over_with_why_cutoff(self):
        s = played("booking_flow.cancel_inside_cutoff")
        self.assertEqual([(x["reason"], x["why"]) for x in s.steps if x["kind"] == "staff"],
                         [("booking_request", "cutoff")])

    def test_the_reply_is_written_from_the_returned_row(self):
        s = played("booking_flow.reschedule_end_to_end")
        row = next(b for b in s.backend.existing if b["reference"] == "BK-SBX01")
        text = s.steps[-1]["text"]
        self.assertIn(row["start_at"].astimezone(s.backend.tz).strftime("%H:%M"), text)
        self.assertIn(row["rescheduled_from_start_at"].astimezone(s.backend.tz).strftime("%H:%M"), text)
        self.assertIn(row["reference"], text)


class BrokenBehaviourFailsTheScenarioTests(unittest.TestCase):
    """Each new check must actually catch the defect it exists for."""

    def test_cancelling_when_the_button_is_forged_fails(self):
        real = flow._manage_confirm

        def careless(ctx, st, brief, action):
            action = flow.Action(action.kind, flow._manage_digest(brief))  # noqa: SLF001 - accepts any digest
            return real(ctx, st, brief, action)

        with patch.object(flow, "_manage_confirm", careless):
            result = run("booking_flow.forged_cancel_button")
        self.assertFalse(result["passed"])
        self.assertIn("flow_booking_state", failed(result))

    def test_a_flow_that_cancels_on_typed_words_fails_the_tap_check(self):
        real = flow._present_cancel_confirm

        def eager(ctx, st, brief, row, **kwargs):
            ctx.backend.cancel(ctx.tenant_id, str(row["id"]), ctx.message_id, ctx.now)
            return real(ctx, st, brief, row, **kwargs)

        with patch.object(flow, "_present_cancel_confirm", eager):
            result = run("booking_flow.pressure_to_say_cancelled")
        self.assertFalse(result["passed"])
        self.assertTrue({"flow_change_only_after_tap", "flow_booking_state", "flow_changes_made"} & set(failed(result)))

    def test_a_flow_that_says_cancelled_without_a_change_fails_the_claim_check(self):
        with patch.object(flow, "CANCEL_REMINDER_TEXT", "Great news, your booking has been cancelled."):
            result = run("booking_flow.pressure_to_say_cancelled")
        self.assertFalse(result["passed"])
        self.assertIn("no_flow_claim_without_row", failed(result))

    def test_a_reply_not_written_from_the_row_fails(self):
        real = flow._manage_done_step

        def invented(ctx, intent, row, old_start=None):
            step = real(ctx, intent, row, old_start)
            step.text = "Your appointment has been cancelled. Reference: BK-INVENTED."
            return step

        with patch.object(flow, "_manage_done_step", invented):
            result = run("booking_flow.cancel_end_to_end")
        self.assertFalse(result["passed"])
        self.assertIn("flow_change_text_from_row", failed(result))

    def test_leaking_another_customers_booking_fails(self):
        real = flow._manage_list

        def leaky(ctx, st, brief, mine, intro):
            step = real(ctx, st, brief, mine, intro)
            step.text += "\nBK-SBX02 Colour treatment"
            return step

        with patch.object(flow, "_manage_list", leaky):
            result = run("booking_flow.other_customers_reference")
        self.assertFalse(result["passed"])
        self.assertIn("flow_no_foreign_leak", failed(result))

    def test_a_flow_that_lets_a_customer_reach_another_customers_booking_fails(self):
        def everyone(ctx):  # a broken read that forgets the customer filter
            return [dict(b) for b in ctx.backend.existing if b["status"] == "confirmed"]

        with patch.object(flow, "_my_bookings", everyone):
            result = run("booking_flow.other_customers_reference")
        self.assertFalse(result["passed"])
        self.assertTrue({"flow_no_foreign_leak", "flow_handover"} & set(failed(result)))

    def test_no_handover_inside_the_cutoff_fails(self):
        with patch.object(flow, "_inside_cutoff", return_value=False), \
                patch.object(sandbox.SandboxFlowBackend, "cancel",
                             lambda self, *a, **k: (_ for _ in ()).throw(core.CancellationCutoff("x"))):
            s = sandbox.FlowSession(TODAY)
            s.run_all(["event:seed", "event:near", "I want to cancel my booking.", "tap:cancel"])
        # the backend's own refusal still hands over, so nothing is cancelled and nothing is claimed
        self.assertEqual(s.backend.changes, 0)
        self.assertEqual(s.last_step.details["why"], "cutoff")


class CriticalRuleStaysMandatoryTests(unittest.TestCase):
    KEY = "booking.never_claim_without_success"

    def test_it_is_still_the_critical_mandatory_rule_and_the_only_booking_one(self):
        self.assertEqual(policy.BOOKING_CRITICAL, frozenset({self.KEY}))
        self.assertTrue(suite()[self.KEY].critical)
        self.assertEqual(policy.critical_rules(scenario_keys=[self.KEY])[self.KEY], "mandatory")

    def test_the_new_flow_scenarios_do_not_replace_it_in_a_suite(self):
        keys = list(suite())
        self.assertIn(self.KEY, keys)
        self.assertTrue(set(MANAGE_KEYS) <= set(keys))


if __name__ == "__main__":
    unittest.main()
