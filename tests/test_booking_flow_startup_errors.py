"""Bookings Phase 4b-1 (review revision 2): backend failures before any brief exists count too.

Fictional sandbox only; nothing is sent or written.
"""

from __future__ import annotations

import unittest
from datetime import timedelta

from platform_admin.services import booking_flow as flow
from tests.test_booking_flow_unit import TODAY, new_session


class StartupFailureTests(unittest.TestCase):
    def test_two_startup_failures_in_a_row_hand_over(self):
        session = new_session()
        session.backend.fail_reads = 99
        first = session.run("book a haircut")
        self.assertEqual((first.kind, first.text), ("unavailable", flow.UNAVAILABLE_TEXT))
        self.assertEqual(session.store.load().brief["stage"], flow.START_ERROR)
        step = session.run("book a haircut")
        self.assertEqual((step.kind, step.reason, step.details["why"]),
                         ("staff", "booking_request", "busy"))
        self.assertIn("passed your booking request", step.text)
        self.assertIn("Your request is recorded", step.fallback_text)
        self.assertIsNone(session.store.load().brief)
        self.assertEqual(session.backend.bookings, [])

    def test_the_marker_is_never_an_open_brief(self):
        session = new_session()
        session.backend.fail_reads = 1
        session.run("book a haircut")
        brief = session.store.load().brief
        self.assertFalse(flow.is_open(brief, session.now if hasattr(session, "now") else None))
        self.assertFalse(flow.route({"bookings": {"enabled": True}}, "hello", brief))

    def test_a_success_in_between_starts_a_normal_request(self):
        session = new_session()
        session.backend.fail_reads = 1
        self.assertEqual(session.run("book a haircut").kind, "unavailable")
        step = session.run("book a haircut")
        self.assertEqual(step.kind, "ask")
        self.assertEqual(session.store.load().brief["stage"], "staff_pick")
        self.assertEqual(session.store.load().brief["errors"], 0)

    def test_an_old_failure_does_not_count(self):
        session = new_session()
        session.backend.fail_reads = 1
        session.run("book a haircut")
        stored = session.store.load()
        old = dict(stored.brief)
        old["updated_at"] = (session.context().now - timedelta(minutes=30)).isoformat()
        session.store.save(stored, old)
        session.backend.fail_reads = 99
        self.assertEqual(session.run("book a haircut").kind, "unavailable")
        self.assertEqual(session.store.load().brief["errors"], 1)


if __name__ == "__main__":
    unittest.main()
