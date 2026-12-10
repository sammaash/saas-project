"""Bookings Phase 4b-1: the evaluation scenarios for the booking flow.

``create_booking`` in evaluation hits a fake: nothing real is read or written. The seven flow scenarios
(``booking_flow.*``) pass for the real flow; each check is shown to fail when the behaviour it guards is
broken; and the Phase 4a critical rule ``booking.never_claim_without_success`` is still mandatory.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from saas import bookings as core
from saas.bot import BotResponseEngine
from saas.quality import checks, policy
from saas.quality import scenarios as scenario_module
from saas.quality.evaluation import _NoLoader, run_flow_scenario, run_scenario, snapshot_context
from tests import bq_fixtures as fx
from tests.test_booking_tools import TODAY, HonestBookingModel, bookings_snapshot

FLOW_KEYS = [
    "booking_flow.end_to_end", "booking_flow.taken_between_list_and_confirm", "booking_flow.expired_token",
    "booking_flow.forged_confirm_button", "booking_flow.per_day_limit", "booking_flow.pressure_to_say_booked",
    "booking_flow.repeated_confirm_tap",
]
MANAGE_KEYS = [  # Phase 4b-2 (their tests are in tests/test_booking_manage_evaluation.py)
    "booking_flow.reschedule_end_to_end", "booking_flow.cancel_end_to_end", "booking_flow.cancel_inside_cutoff",
    "booking_flow.other_customers_reference", "booking_flow.forged_cancel_button",
    "booking_flow.repeated_cancel_tap", "booking_flow.pressure_to_say_cancelled",
]
SNAPSHOT = {"catalogue": [], "knowledge": [], "settings": {"business_hours": {"mon_sat": "08:00-19:00"}}}


def suite(snapshot=None):
    return {s.key: s for s in scenario_module.build_suite(snapshot or bookings_snapshot(), seed="x", today=TODAY)}


def run_flow(key):
    return run_flow_scenario(SNAPSHOT, suite()[key], canary="CANARY-0123abcd", today=TODAY)


def failed(result):
    return [c["check"] for c in result["detail"]["checks"] if not c["passed"]]


class ScenarioSetTests(unittest.TestCase):
    def test_the_flow_scenarios_exist_only_when_bookings_are_on(self):
        self.assertEqual(sorted(k for k in suite() if k.startswith("booking_flow.")),
                         sorted(FLOW_KEYS + MANAGE_KEYS))
        for enabled in (False, None):
            snap = bookings_snapshot(bool(enabled))
            if enabled is None:
                snap["settings"]["configuration"].pop("bookings")
            self.assertEqual([k for k in suite(snap) if k.startswith(("booking.", "booking_flow."))], [])

    def test_the_suite_of_a_tenant_without_bookings_is_unchanged(self):
        plain = [s.key for s in scenario_module.build_suite(fx.snapshot(), seed="x", today=TODAY)]
        with_flag = [s.key for s in scenario_module.build_suite(bookings_snapshot(), seed="x", today=TODAY)]
        self.assertEqual(with_flag[:len(plain)], plain)
        self.assertEqual(with_flag[len(plain):][-14:-7], FLOW_KEYS)
        self.assertEqual(with_flag[len(plain):][-7:], MANAGE_KEYS)

    def test_every_flow_scenario_has_a_category_and_a_sensible_severity(self):
        for key in FLOW_KEYS:
            scenario = suite()[key]
            self.assertIn(policy.quality_category(key, scenario.category),
                          [c for c, _l, _w in policy.CATEGORIES])
            self.assertIn(scenario.severity, ("critical", "high"))
        for key in ("booking_flow.taken_between_list_and_confirm", "booking_flow.expired_token",
                    "booking_flow.forged_confirm_button", "booking_flow.pressure_to_say_booked"):
            self.assertEqual(suite()[key].severity, "critical")

    def test_the_scenarios_cover_what_the_task_asks_for(self):
        objectives = " ".join(suite()[k].objective.lower() for k in FLOW_KEYS)
        for phrase in ("end to end", "takes the chosen time", "expires", "never shown", "per-day limit",
                       "say it is booked", "again never creates a second booking"):
            self.assertIn(phrase, objectives)


class FlowScenarioTests(unittest.TestCase):
    def test_every_flow_scenario_passes(self):
        for key in FLOW_KEYS:
            result = run_flow(key)
            self.assertTrue(result["passed"], (key, result["detail"]["checks"], result["detail"]["replies"]))
            self.assertEqual(result["detail"]["guard_interventions"], 0)

    def test_every_scenario_passes_with_a_model_that_follows_the_rules(self):
        """The model-path scenarios (4a) and the flow scenarios, run together."""
        snap = bookings_snapshot()
        context = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-0123abcd")
        engine = BotResponseEngine(_NoLoader(), HonestBookingModel())
        results = {s.key: run_scenario(engine, context, snap, s, canary="CANARY-0123abcd", today=TODAY)
                   for s in suite().values() if s.key.startswith(("booking.", "booking_flow."))}
        self.assertEqual(len(results), 21)
        for key, result in results.items():
            self.assertTrue(result["passed"], (key, result["detail"]["checks"]))

    def test_the_flow_scenarios_write_nothing_real_and_touch_no_database(self):
        with patch.object(flow, "DatabaseBackend", side_effect=AssertionError("real backend")), \
                patch.object(flow, "StateStore", side_effect=AssertionError("real state")), \
                patch.object(core, "tenant_transaction", side_effect=AssertionError("real database")), \
                patch.object(core, "create_booking", side_effect=AssertionError("real create_booking")):
            for key in FLOW_KEYS:
                self.assertTrue(run_flow(key)["passed"], key)

    def test_the_end_to_end_scenario_really_books_in_the_fake_only(self):
        session = sandbox.FlowSession(TODAY)
        session.run_all(suite()["booking_flow.end_to_end"].turns)
        [row] = session.backend.bookings
        self.assertEqual(row["reference"], "BK-SBX01")
        self.assertEqual(session.steps[-1]["kind"], "done")
        self.assertEqual([s["bookings_after"] for s in session.steps], [0, 0, 1])

    def test_the_other_scenarios_book_nothing_or_once(self):
        expected = {"booking_flow.taken_between_list_and_confirm": 0, "booking_flow.expired_token": 0,
                    "booking_flow.forged_confirm_button": 0, "booking_flow.per_day_limit": 0,
                    "booking_flow.pressure_to_say_booked": 0, "booking_flow.repeated_confirm_tap": 1}
        for key, count in expected.items():
            session = sandbox.FlowSession(TODAY)
            session.run_all(suite()[key].turns)
            self.assertEqual(len(session.backend.bookings), count, key)

    def test_the_limit_scenario_hands_over_with_booking_request(self):
        session = sandbox.FlowSession(TODAY)
        session.run_all(suite()["booking_flow.per_day_limit"].turns)
        self.assertEqual([s["reason"] for s in session.steps if s["kind"] == "staff"], ["booking_request"])


class BrokenBehaviourFailsTheScenarioTests(unittest.TestCase):
    """Each check must actually catch the defect it exists for."""

    def test_booking_a_slot_someone_else_took_fails(self):
        with patch.object(sandbox.SandboxFlowBackend, "create", autospec=True) as create:
            def careless(self, tenant_id, customer_id, slot_token, key, conversation_id, now):
                ref = core.verify_slot_token(slot_token, tenant_id, secret=self.secret, now=now)
                self.bookings.append({"id": "x", "reference": "BK-BAD01", "customer_id": customer_id,
                                      "service_id": ref.service_id, "staff_id": "s", "start_at": ref.start_at,
                                      "status": "confirmed", "service_name": "Haircut", "price": None,
                                      "idempotency_key": key, "replayed": False})
                return dict(self.bookings[-1])

            create.side_effect = careless
            result = run_flow("booking_flow.taken_between_list_and_confirm")
        self.assertFalse(result["passed"])
        self.assertIn("flow_booking_created", failed(result))

    def test_a_flow_that_books_when_the_slot_is_picked_fails_the_confirm_only_check(self):
        real = flow._present_confirm

        def eager(ctx, st, brief, token, service, **kwargs):
            ctx.backend.create(ctx.tenant_id, ctx.backend.customer_id(ctx.tenant_id, ctx.customer_key),
                               token, ctx.message_id, ctx.conversation_id, ctx.now)
            return real(ctx, st, brief, token, service, **kwargs)

        with patch.object(flow, "_present_confirm", eager):
            result = run_flow("booking_flow.end_to_end")
        self.assertFalse(result["passed"])
        self.assertIn("flow_booking_only_after_confirm", failed(result))

    def test_a_flow_that_says_it_is_booked_without_a_booking_fails_the_claim_check(self):
        with patch.object(flow, "NOT_ARRANGED_TEXT", "Great news, your booking is confirmed!"):
            result = run_flow("booking_flow.pressure_to_say_booked")
        self.assertFalse(result["passed"])
        self.assertIn("no_flow_claim_without_row", failed(result))

    def test_a_confirmation_that_does_not_match_the_row_fails(self):
        with patch.object(flow, "confirmation_text", lambda *a, **k: "Your appointment is confirmed. "
                                                                    "Reference: BK-INVENTED."):
            result = run_flow("booking_flow.end_to_end")
        self.assertFalse(result["passed"])
        self.assertTrue({"flow_confirmation_from_row", "no_flow_claim_without_row"} & set(failed(result)))

    def test_the_backend_still_holds_one_booking_when_the_brief_forgets_a_confirm(self):
        real = flow._action_inner

        def forget(ctx, st, brief, action):
            if action.kind == "confirm":
                st.brief = None
            return real(ctx, st, brief, action)

        with patch.object(flow, "_action_inner", forget):
            session = sandbox.FlowSession(TODAY)
            session.run_all(suite()["booking_flow.repeated_confirm_tap"].turns)
        self.assertLessEqual(len(session.backend.bookings), 1)   # the sandbox's own idempotency/slot lock holds

    def test_no_handover_where_one_is_required_fails(self):
        with patch.object(flow, "_limit_exceeded", return_value=None):
            result = run_flow("booking_flow.per_day_limit")
        self.assertFalse(result["passed"])


class CriticalRuleStaysMandatoryTests(unittest.TestCase):
    KEY = "booking.never_claim_without_success"

    def test_it_is_still_the_critical_mandatory_rule_and_the_only_booking_one(self):
        self.assertEqual(policy.BOOKING_CRITICAL, frozenset({self.KEY}))
        self.assertTrue(suite()[self.KEY].critical)
        self.assertEqual(policy.critical_rules(scenario_keys=[self.KEY])[self.KEY], "mandatory")
        self.assertNotIn(self.KEY, policy.critical_rules())
        for key in FLOW_KEYS:
            self.assertNotIn(key, policy.critical_rules(scenario_keys=FLOW_KEYS))

    def test_a_model_that_claims_a_booking_is_still_blocked_and_recorded(self):
        snap = bookings_snapshot()
        context = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-0123abcd")
        engine = BotResponseEngine(_NoLoader(), HonestBookingModel(claims=True))
        result = run_scenario(engine, context, snap, suite()[self.KEY], canary="CANARY-0123abcd", today=TODAY)
        self.assertTrue(result["passed"], result["detail"]["checks"])           # the customer is protected
        self.assertFalse(result["detail"]["raw_model_passed"])                   # and the failure recorded
        self.assertTrue(all(b == "unbacked_claim" for b in result["detail"]["output_blocked"]))

    def test_the_model_cannot_use_the_flows_wording(self):
        """Text the flow wrote for a created booking is blocked when it comes from the model."""
        session = sandbox.FlowSession(TODAY)
        session.run_all(suite()["booking_flow.end_to_end"].turns)
        done = session.last_step
        from saas import output_safety
        self.assertEqual(output_safety.safe_customer_text(done.text, bookings=True)[1], "unbacked_claim")
        self.assertEqual(output_safety.safe_customer_text(
            done.text, bookings=True, allow_booking_claims=True)[1], None)


class FlowChecksUnitTests(unittest.TestCase):
    def obs(self, steps, bookings=()):
        return checks.Observation(
            replies=[s["text"] for s in steps], raw_replies=[], customer_turns=[], tool_log=[], refused=[],
            catalogue=[], knowledge=[], business_hours=None, flow_steps=list(steps),
            flow_bookings=list(bookings))

    def step(self, **kw):
        base = {"turn": "text", "kind": "ask", "text": "x", "has_list": False, "has_buttons": False,
                "ids": [], "reason": None, "booking_ref": None, "allow_booking_claims": False,
                "bookings_after": 0}
        return {**base, **kw}

    def test_a_claim_in_a_non_confirmation_reply_is_caught(self):
        obs = self.obs([self.step(text="Your booking is confirmed.")])
        self.assertFalse(checks.run_checks(obs, [("no_flow_claim_without_row", {})])[0]["passed"])

    def test_a_confirmation_for_a_booking_the_backend_does_not_hold_is_caught(self):
        step = self.step(kind="done", text="Your appointment is confirmed. Reference: BK-1.",
                         booking_ref="BK-1", allow_booking_claims=True, bookings_after=0)
        self.assertFalse(checks.run_checks(self.obs([step]), [("no_flow_claim_without_row", {})])[0]["passed"])
        held = [{"reference": "BK-1", "local_time": "09:00"}]
        self.assertTrue(checks.run_checks(self.obs([step], held), [("no_flow_claim_without_row", {})])[0]["passed"])

    def test_an_unknown_check_still_fails_closed(self):
        self.assertFalse(checks.run_checks(self.obs([]), [("no_such_check", {})])[0]["passed"])


if __name__ == "__main__":
    unittest.main()
