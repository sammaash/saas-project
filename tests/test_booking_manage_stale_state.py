"""Bookings Phase 4b-2 (review r3): a confirm button is bound to the booking AS THE CUSTOMER SAW IT.

If staff (or anything else) change the booking between the confirm message and the tap, the old button
changes nothing: the customer is shown the booking as it is now and asked again. Sandbox only; nothing
real is read or written. Fictional numbers only.
"""

from __future__ import annotations

import unittest
from datetime import timedelta

from platform_admin.services import booking_flow as flow
from tests.test_booking_manage_unit import MONDAY, own, session


def move(row, hours):
    row["start_at"] = row["start_at"] + timedelta(hours=hours)
    row["end_at"] = row["end_at"] + timedelta(hours=hours)


class StaleCancelTests(unittest.TestCase):
    def test_a_cancel_button_from_before_staff_moved_the_booking_cancels_nothing(self):
        s = session("event:seed", "Please cancel my appointment")
        old_button = s.last_manage_id["cancel"]
        move(own(s), 2)                                   # staff moved it 14:00 -> 16:00
        step = s.tap(old_button)
        self.assertEqual(step.kind, "confirm")
        self.assertFalse(step.allow_booking_claims)
        self.assertIn(flow.CHANGED_TEXT, step.text)
        self.assertIn("16:00", step.text)                 # shown as it is now
        self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))
        self.assertNotEqual(s.last_manage_id["cancel"], old_button)
        self.assertEqual(s.tap(old_button).kind, "confirm")   # the old button stays dead
        self.assertEqual(s.backend.changes, 0)
        s.run("tap:cancel")                               # the new button, for what is shown now, works
        self.assertEqual((s.last_step.kind, s.backend.changes, own(s)["status"]), ("done", 1, "cancelled"))

    def test_a_change_of_specialist_or_status_also_makes_the_button_stale(self):
        for change in ({"staff_id": "00000000-0000-4000-8000-0000000000ff"}, {"status": "pending"}):
            s = session("event:seed", "Please cancel my appointment")
            own(s).update(change)
            s.run("tap:cancel")
            self.assertEqual((s.last_step.kind, s.backend.changes), ("confirm", 0), change)
            self.assertIn(flow.CHANGED_TEXT, s.last_step.text, change)

    def test_an_unchanged_booking_still_cancels_on_the_first_tap(self):
        s = session("event:seed", "Please cancel my appointment", "tap:cancel")
        self.assertEqual((s.last_step.kind, s.backend.changes), ("done", 1))


class StaleRescheduleTests(unittest.TestCase):
    def test_a_move_button_from_before_staff_moved_the_booking_moves_nothing(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1")
        self.assertEqual(s.last_step.kind, "confirm")
        old_button = s.last_manage_id["reschedule"]
        before = own(s)["start_at"]
        move(own(s), 1)                                   # staff moved it in the meantime
        step = s.tap(old_button)
        self.assertNotEqual(step.kind, "done")
        self.assertFalse(step.allow_booking_claims)
        self.assertIn(flow.CHANGED_TEXT, step.text)
        self.assertEqual(s.backend.changes, 0)
        self.assertEqual(own(s)["start_at"], before + timedelta(hours=1))
        self.assertEqual(s.tap(old_button).kind != "done", True)
        self.assertEqual(s.backend.changes, 0)

    def test_an_unchanged_booking_still_moves_on_the_first_tap(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1", "tap:reschedule")
        self.assertEqual((s.last_step.kind, s.backend.changes), ("done", 1))


if __name__ == "__main__":
    unittest.main()
