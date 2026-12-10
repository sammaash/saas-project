"""Bookings Phase 4b-1: with bookings OFF nothing changes, now including the router.

``test_booking_tools.OffMeansUnchangedTests`` (Phase 4a) still pins the system prompts, the allowed
tools and the customer-facing replies. This file pins the new routing decision the same way: the
golden values in ``bookings_off_router_golden.json`` say that no message, in any state, enters the
booking flow for a tenant whose ``configuration.bookings.enabled`` is not exactly true. The webhook
side (a booking button is ignored, a sentence goes to the normal bot, no flow code runs) is in
``test_booking_flow_webhook.BookingsOffTests``.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from platform_admin.services import booking_flow as flow
from saas import bookings as core
from tests import bookings_off_router_probe as probe
from tests import test_booking_tools as four_a


class RouterOffMeansUnchangedTests(unittest.TestCase):
    GOLDEN = json.loads((Path(__file__).parent / "bookings_off_router_golden.json").read_text("utf-8"))

    def test_the_router_fingerprint_is_unchanged(self):
        self.assertEqual(probe.fingerprint(), self.GOLDEN)

    def test_no_off_tenant_message_ever_enters_the_flow(self):
        for label, configuration in probe.CONFIGURATIONS.items():
            rows = probe.rows_for(configuration)
            self.assertTrue(rows, label)
            for text, brief, quotation_open, routed, applied in rows:
                self.assertFalse(routed or applied, (label, text, brief, quotation_open))
            self.assertEqual(self.GOLDEN[label]["routed"], 0)

    def test_the_golden_covers_every_configuration_text_and_state(self):
        self.assertEqual(sorted(self.GOLDEN), sorted(probe.CONFIGURATIONS))
        for entry in self.GOLDEN.values():
            self.assertEqual(entry["asked"], len(probe.TEXTS) * len(probe.BRIEFS) * 2)

    def test_only_an_explicit_true_turns_the_router_on(self):
        for configuration in probe.CONFIGURATIONS.values():
            self.assertFalse(core.bookings_enabled(configuration))
        self.assertTrue(flow.route({"bookings": {"enabled": True}}, "I want to book a haircut", None))

    def test_the_4a_fingerprint_probe_still_matches_its_golden(self):
        """The phase 4a golden (recorded before any booking code) is unchanged by the flow."""
        golden = four_a.OffMeansUnchangedTests.GOLDEN
        self.assertEqual(four_a.probe.fingerprint(), golden)


if __name__ == "__main__":
    unittest.main()
