"""G33: J3 classifies claims refused by the 0050/0051 database guards (0050_ADVERSARIAL_TEST_SPEC.md).

Spec row G33: "J3 run with a defective claim injected -> log line code=FIFO_GUARD_REFUSAL (after the
worker change), not CLAIM_ERROR; no provider call; cycle continues for other conversations".

The defective claims run on the real app_backend tenant transaction, so the refusals come from the
real 0050 H1 head guard and the real 0051 message suppression guard (full migration chain 0001-0051).
"""
from __future__ import annotations

import logging
import re
import unittest
from unittest import mock

from platform_admin.services import dispatch_engine as de
from platform_admin.worker import dispatch as wd

try:
    from .test_s6_2_1_dispatch_jobs import _JobTestCase, _rows, _Tracking
except ImportError:  # pragma: no cover
    from test_s6_2_1_dispatch_jobs import _JobTestCase, _rows, _Tracking  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Unit: the classifier (no database)
# ---------------------------------------------------------------------------
class _Diag:
    def __init__(self, primary):
        self.message_primary = primary


class _PgError(Exception):
    def __init__(self, sqlstate, primary):
        super().__init__(primary)
        self.sqlstate = sqlstate
        self.diag = _Diag(primary)


class ClassifierTests(unittest.TestCase):
    def test_head_guard_is_the_fifo_guard_refusal_with_its_rule(self):
        r = wd.classify_guard_refusal(_PgError(
            "23514", "dispatch_head: H1.1 seq 2 is not the conversation head; earlier 1 is unresolved"))
        self.assertEqual(r, wd.GuardRefusal("FIFO_GUARD_REFUSAL", "dispatch_head", "H1.1"))

    def test_h12_and_allocation_rules(self):
        self.assertEqual(wd.classify_guard_refusal(_PgError(
            "23514", "dispatch_head: H1.2 seq 1 cannot be claimed while 2 is in flight")).rule, "H1.2")
        r = wd.classify_guard_refusal(_PgError(
            "23514", "dispatch_allocation: H2.4 counter not consumed: seq 5 is not registered"))
        self.assertEqual(r, wd.GuardRefusal("DISPATCH_GUARD_REFUSAL", "dispatch_allocation", "H2.4"))

    def test_suppression_guard_has_no_rule_id(self):
        r = wd.classify_guard_refusal(_PgError(
            "23514", "dispatch_suppression: pending -> suppressed needs a reason (owner_bulk or mode_ineligible)"))
        self.assertEqual(r, wd.GuardRefusal("DISPATCH_GUARD_REFUSAL", "dispatch_suppression", "-"))

    def test_only_23514_with_a_known_prefix_counts(self):
        for error in (
            _PgError("23514", 'new row for relation "messages" violates check constraint "x"'),  # ordinary check
            _PgError("42501", "dispatch_suppression: only an active owner of this tenant may preview"),
            _PgError("22023", "dispatch_suppression: select at least one conversation"),
            _PgError("23514", "Dispatch_head: H1.1 wrong case"),
            _PgError("23514", "note: dispatch_head: H1.1 not at the start"),
            RuntimeError("dispatch_head: H1.1 without a sqlstate"),
            None,
        ):
            with self.subTest(error=error):
                self.assertIsNone(wd.classify_guard_refusal(error))

    def test_found_in_the_cause_chain(self):
        try:
            try:
                raise _PgError("23514", "dispatch_head: H1.1 seq 3 is not the conversation head; earlier 2")
            except _PgError as inner:
                raise RuntimeError("wrapped") from inner
        except RuntimeError as outer:
            self.assertEqual(wd.classify_guard_refusal(outer).code, "FIFO_GUARD_REFUSAL")

    def test_only_the_prefix_and_rule_are_returned(self):
        r = wd.classify_guard_refusal(_PgError("23514", "dispatch_head: H1.1 seq 2 secret-looking text 2547000"))
        self.assertNotIn("2547000", repr(r))
        self.assertNotIn("seq", repr(r))


# ---------------------------------------------------------------------------
# Database: a J3 run with a defective claim injected (G33)
# ---------------------------------------------------------------------------
def _defective_non_head_claim(target_conversation):
    """claim_head that, for one conversation, claims the LAST pending message instead of the head."""
    real = de.claim_head

    def claim(cursor, *, tenant_id, conversation_id, lease_s, kinds=None):
        if conversation_id != target_conversation:
            return real(cursor, tenant_id=tenant_id, conversation_id=conversation_id, lease_s=lease_s, kinds=kinds)
        cursor.execute(
            "update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(), "
            " claim_generation = claim_generation + 1, claim_expires_at = clock_timestamp() + interval '1 minute', "
            " dispatched_at = clock_timestamp() "
            "where id = (select id from public.messages where conversation_id = %s and dispatch_state = 'pending' "
            "            order by dispatch_seq desc limit 1)",
            (conversation_id,),
        )
        raise AssertionError("the 0050 head guard should have refused this claim")

    return claim


def _defective_reasonless_suppression(target_conversation):
    """claim_head that, for one conversation, suppresses the head without the 0051 reason."""
    real = de.claim_head

    def claim(cursor, *, tenant_id, conversation_id, lease_s, kinds=None):
        if conversation_id != target_conversation:
            return real(cursor, tenant_id=tenant_id, conversation_id=conversation_id, lease_s=lease_s, kinds=kinds)
        cursor.execute(
            "update public.messages set dispatch_state = 'suppressed' "
            "where id = (select id from public.messages where conversation_id = %s and dispatch_state = 'pending' "
            "            order by dispatch_seq limit 1)",
            (conversation_id,),
        )
        raise AssertionError("the 0051 suppression guard should have refused this write")

    return claim


def _defective_programming_error(target_conversation):
    real = de.claim_head

    def claim(cursor, *, tenant_id, conversation_id, lease_s, kinds=None):
        if conversation_id != target_conversation:
            return real(cursor, tenant_id=tenant_id, conversation_id=conversation_id, lease_s=lease_s, kinds=kinds)
        raise KeyError("not a database refusal")

    return claim


class G33RefusalClassificationTests(_JobTestCase):
    def _two_conversations(self):
        bad, good = self.tenant.conversation(), self.tenant.conversation()
        self.tenant.messages(self.app_url, bad, 2, prefix="bad")
        self.tenant.messages(self.app_url, good, 1, prefix="good")
        return bad, good

    def _run(self, defective):
        provider = _Tracking()
        with mock.patch.object(wd, "claim_head", defective), \
                self.assertLogs("platform_admin.worker.dispatch", level=logging.WARNING) as logs:
            summary = wd.run_dispatch(self.tenant.id, self.cfg(), provider)
        return summary, provider, "\n".join(logs.output)

    def test_g33_head_guard_refusal_is_classified_no_provider_call_cycle_continues(self):
        bad, good = self._two_conversations()
        summary, provider, log = self._run(_defective_non_head_claim(bad))

        self.assertIn("code=FIFO_GUARD_REFUSAL", log)
        self.assertIn(f"conversation={bad} guard=dispatch_head rule=H1.1", log)
        self.assertIn("ERROR:platform_admin.worker.dispatch", log)     # a defect alert, not a warning
        self.assertNotIn("CLAIM_ERROR", log)
        # no message body in the log (word-bounded: random UUIDs in the log can end in "bad1")
        self.assertIsNone(re.search(r"\bbad1\b", log))
        self.assertIsNone(re.search(r"\bbad2\b", log))
        self.assertEqual(summary.guard_refusals, 1)
        self.assertEqual(summary.errors, [f"claim {bad}: FIFO_GUARD_REFUSAL dispatch_head H1.1"])
        # no provider call for the refused conversation; the other conversation was still dispatched
        self.assertEqual(provider.sent, ["good1"])
        self.assertEqual((summary.claimed, summary.sent), (1, 1))
        # the refused claim rolled back: both messages still pending
        self.assertEqual([r[1] for r in _rows(bad)], ["pending", "pending"])
        self.assertEqual([r[1] for r in _rows(good)], ["sent"])

    def test_g33_compliant_run_afterwards_dispatches_in_order(self):
        bad, _ = self._two_conversations()
        self._run(_defective_non_head_claim(bad))
        provider = _Tracking()
        for _ in range(3):
            wd.run_dispatch(self.tenant.id, self.cfg(), provider)
        self.assertEqual([r[1] for r in _rows(bad)], ["sent", "sent"])
        self.assertEqual(provider.sent, ["bad1", "bad2"])

    def test_suppression_guard_refusal_is_a_dispatch_guard_refusal(self):
        bad, good = self._two_conversations()
        summary, provider, log = self._run(_defective_reasonless_suppression(bad))
        self.assertIn(f"code=DISPATCH_GUARD_REFUSAL tenant_id={self.tenant.id} conversation={bad} "
                      "guard=dispatch_suppression rule=-", log)
        self.assertNotIn("CLAIM_ERROR", log)
        self.assertEqual(summary.guard_refusals, 1)
        self.assertEqual(provider.sent, ["good1"])
        self.assertEqual([r[1] for r in _rows(bad)], ["pending", "pending"])

    def test_other_claim_faults_stay_claim_error(self):
        bad, good = self._two_conversations()
        summary, provider, log = self._run(_defective_programming_error(bad))
        self.assertIn(f"dispatch code=CLAIM_ERROR tenant_id={self.tenant.id} KeyError", log)
        self.assertNotIn("GUARD_REFUSAL", log)
        self.assertEqual(summary.guard_refusals, 0)
        self.assertEqual(summary.errors, [f"claim {bad}: KeyError"])
        self.assertEqual(provider.sent, ["good1"])


if __name__ == "__main__":
    unittest.main()
