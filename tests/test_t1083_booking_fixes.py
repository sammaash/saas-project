"""T1083: day in multi-day time rows, bare Cancel, generic book request, Markdown bold, _spawn kwargs.

Runs the real flow over the in-memory sandbox (fictional data, nothing sent, no database).
"""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from platform_admin.services import starter_templates
from platform_admin.services import whatsapp as whatsapp_service

TODAY = date(2026, 12, 10)
ON = {"bookings": {"enabled": True}}
DAY_TITLE = r"^[A-Z][a-z]{2} \d{1,2} [A-Z][a-z]{2} \d\d:\d\d$"


def session(*script):
    s = sandbox.FlowSession(TODAY, configuration=ON)
    s.run_all(script)
    return s


def spread_over_days(s, days=4, per_day=3):
    """Availability that always spans several days (what a 'no times that day' look-ahead returns)."""
    real = s.backend.availability

    def spread(tenant_id, service_id, date_from, date_to, staff_id, now):
        out = []
        for n in range(days):
            day = date_from + timedelta(days=n)
            out.extend(real(tenant_id, service_id, day, day, staff_id, now)[:per_day])
        return out

    s.backend.availability = spread


def own(s):
    return next(b for b in s.backend.existing if b["reference"] == "BK-SBX01")


class TimeRowsCarryTheDayTests(unittest.TestCase):
    def test_new_booking_buttons_over_several_days_carry_the_day_within_20_chars(self):
        s = sandbox.FlowSession(TODAY, configuration=ON)
        spread_over_days(s, days=3, per_day=1)
        step = s.run("book a haircut with Amina next week")
        self.assertEqual(step.reply, "buttons")
        titles = [b["title"] for b in step.buttons if b["id"] != flow.MORE_ID]
        self.assertTrue(titles)
        for title in titles:
            self.assertRegex(title, DAY_TITLE)
        self.assertTrue(all(len(b["title"]) <= 20 for b in step.buttons))

    def test_more_times_list_over_several_days_carries_the_day_within_24_chars(self):
        s = sandbox.FlowSession(TODAY, configuration=ON)
        spread_over_days(s)
        s.run("book a haircut with Amina next week")
        opened = s.run("tap:more")
        rows = [r for sec in opened.sections for r in sec["rows"]]
        self.assertGreater(len(rows), 2)
        for row in rows:
            self.assertRegex(row["title"], DAY_TITLE)
            self.assertLessEqual(len(row["title"]), 24)

    def test_reschedule_list_over_several_days_carries_the_day(self):
        s = sandbox.FlowSession(TODAY, configuration=ON)
        s.run("event:seed")
        spread_over_days(s)
        step = s.run("I need to reschedule my appointment to Monday 14 December")
        rows = [r for sec in step.sections for r in sec["rows"]]
        self.assertGreater(len({r["title"][:6] for r in rows}), 1)
        for row in rows:
            self.assertRegex(row["title"], DAY_TITLE)
            self.assertLessEqual(len(row["title"]), 24)
        self.assertEqual(s.backend.changes, 0)

    def test_titles_stay_short_when_all_times_are_on_one_day(self):
        s = sandbox.FlowSession(TODAY, configuration=ON)
        real = s.backend.availability
        s.backend.availability = lambda *a, **k: real(*a, **k)[:4]
        step = s.run("book a haircut with Amina on Monday")
        self.assertEqual([b["title"] for b in step.buttons], ["09:00", "11:00", "More times"])
        opened = s.run("tap:more")
        self.assertEqual([r["title"] for sec in opened.sections for r in sec["rows"]],
                         ["09:00", "11:00", "12:00", "13:00"])

    def test_the_longest_possible_titles_fit_whatsapp_limits(self):
        class Slot:
            def __init__(self, start):
                self.start_at, self.staff_id, self.token = start, None, "t" + start.isoformat()

        from datetime import datetime, timezone
        tz = flow._zone("Africa/Nairobi")
        slots = [Slot(datetime(2026, 9, 30 - i, 20, 30, tzinfo=timezone.utc)) for i in range(3)]
        _, sections, _ = flow._slot_rows(slots, tz, {}, "Haircut")
        for sec in sections:
            for row in sec["rows"]:
                self.assertLessEqual(len(row["title"]), 24)
        self.assertLessEqual(len(flow._time_label(slots[0], tz, True)), 20)


class BareCancelTests(unittest.TestCase):
    BARE = ("cancel", "Cancel", "CANCEL!", "cancel please", "Cancel.", "ok cancel", "cancel pls?",
            "cancel it", "Cancel that.", "cancel the booking", "CANCEL THE BOOKING!", "cancel it please")

    def test_the_wording_is_only_a_bare_cancel(self):
        for text in self.BARE:
            self.assertTrue(flow.bare_cancel(text), text)
            self.assertTrue(flow.intent_in(text), text)
            self.assertTrue(flow.route(ON, text, None), text)
        for text in ("cancel my order", "cancel the quotation", "please cancel the delivery tomorrow",
                     "don't cancel", "cancellation policy?", "", "I want to cancel my subscription"):
            self.assertFalse(flow.bare_cancel(text), text)
        self.assertFalse(flow.route(None, "cancel", None))
        self.assertFalse(flow.route({"bookings": {"enabled": False}}, "cancel", None))

    def test_bare_cancel_after_a_completed_reschedule_asks_to_confirm_that_booking(self):
        s = session("event:seed", "I need to reschedule my appointment to Monday 14 December",
                    "tap:slot:1", "tap:reschedule")
        self.assertEqual(s.last_step.kind, "done")
        moved_to = own(s)["start_at"]
        self.assertEqual(s.backend.changes, 1)
        for text in ("Cancel", "cancel please"):
            s.run(text)
            step = s.last_step
            self.assertEqual((step.kind, step.reply), ("confirm", "buttons"), text)
            self.assertTrue(step.buttons[0]["id"].startswith(flow.CANCEL_PREFIX))
            self.assertEqual(step.buttons[1]["id"], flow.KEEP_ID)
            self.assertIn("BK-SBX01", step.text)
            self.assertEqual(s.backend.changes, 1)  # nothing cancelled yet
            self.assertEqual(own(s)["status"], "confirmed")
            self.assertEqual(own(s)["start_at"], moved_to)
        self.assertNotIn("staff", [x["kind"] for x in s.steps])  # never handed to staff
        s.run("tap:cancel")
        self.assertEqual(s.last_step.kind, "done")
        self.assertEqual((own(s)["status"], s.backend.changes), ("cancelled", 2))

    def test_required_phrases_take_the_same_path_for_one_several_and_no_bookings(self):
        phrases = ("cancel it", "cancel that", "cancel please", "cancel the booking", "Cancel The Booking.")
        for text in phrases:
            s = session("event:seed", text)
            self.assertEqual((s.last_step.kind, s.last_step.reply), ("confirm", "buttons"), text)
            self.assertTrue(s.last_step.buttons[0]["id"].startswith(flow.CANCEL_PREFIX), text)
            self.assertEqual((own(s)["status"], s.backend.changes), ("confirmed", 0), text)
            self.assertNotIn("staff", [x["kind"] for x in s.steps], text)
            none = session(text)
            self.assertEqual(none.last_step.kind, "none_upcoming", text)
            self.assertIsNone(none.last_step.reason, text)
            many = sandbox.FlowSession(TODAY, configuration=ON)
            many.run("event:seed")
            base = own(many)
            for n in range(2):
                start = base["start_at"] + timedelta(days=n + 1)
                many.backend.existing.append({**base, "id": f"00000000-0000-4000-8000-00000000009{n}",
                                              "reference": f"BK-EXT0{n}", "start_at": start,
                                              "end_at": start + timedelta(hours=1)})
            step = many.run(text)
            self.assertEqual((step.kind, step.reply), ("ask", "list"), text)
            self.assertEqual(many.backend.changes, 0, text)

    def test_cancel_it_inside_a_new_booking_flow_is_not_the_cancel_confirm(self):
        # Inside a NEW-booking flow only the plain stop wording ends it (unchanged); "cancel it"
        # must not start the cancel confirm of the existing booking.
        s = session("event:seed", "I want to book a haircut", "cancel it")
        self.assertNotEqual(s.last_step.kind, "confirm")
        self.assertEqual((own(s)["status"], s.backend.changes), ("confirmed", 0))

    def test_bare_cancel_with_one_booking_never_cancels_without_the_button(self):
        s = session("event:seed", "cancel")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertEqual((own(s)["status"], s.backend.changes), ("confirmed", 0))
        s.run("yes")  # a typed yes cancels nothing
        self.assertEqual((own(s)["status"], s.backend.changes), ("confirmed", 0))

    def test_bare_cancel_with_several_bookings_shows_the_pick_list(self):
        s = sandbox.FlowSession(TODAY, configuration=ON)
        s.run("event:seed")
        base = own(s)
        for n in range(2):
            start = base["start_at"] + timedelta(days=n + 1)
            s.backend.existing.append({**base, "id": f"00000000-0000-4000-8000-00000000009{n}",
                                       "reference": f"BK-EXT0{n}", "start_at": start,
                                       "end_at": start + timedelta(hours=1)})
        step = s.run("cancel")
        rows = [r for sec in step.sections for r in sec["rows"]]
        self.assertEqual((step.kind, step.reply, len(rows)), ("ask", "list", 3))
        self.assertTrue(all(r["id"].startswith(flow.PICK_PREFIX) for r in rows))
        self.assertEqual(s.backend.changes, 0)
        s.run("tap:pick:2")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertEqual(s.backend.changes, 0)

    def test_bare_cancel_with_several_bookings_uses_the_one_just_rescheduled(self):
        s = sandbox.FlowSession(TODAY, configuration=ON)
        s.run("event:seed")
        base = own(s)
        start = base["start_at"] + timedelta(days=3)
        s.backend.existing.append({**base, "id": "00000000-0000-4000-8000-000000000099",
                                   "reference": "BK-EXT99", "start_at": start,
                                   "end_at": start + timedelta(hours=1)})
        s.run_all(["I need to reschedule BK-SBX01 to Monday 14 December", "tap:slot:1", "tap:reschedule"])
        self.assertEqual(s.last_step.kind, "done")
        s.run("cancel")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertIn("BK-SBX01", s.last_step.text)
        s.now += timedelta(minutes=31)  # too long ago to assume: ask which one
        s.run_all(["tap:keep", "cancel"])
        self.assertEqual((s.last_step.kind, s.last_step.reply), ("ask", "list"))

    def test_bare_cancel_with_no_booking_says_so_and_never_hands_over(self):
        s = session("cancel")
        self.assertEqual(s.last_step.kind, "none_upcoming")
        self.assertEqual(s.last_step.text, flow.NO_UPCOMING_TO_CANCEL_TEXT)
        self.assertIn("no upcoming booking", s.last_step.text)
        self.assertEqual(s.last_step.reason, None)
        self.assertEqual(s.backend.changes, 0)

    def test_bare_cancel_inside_a_new_booking_flow_still_stops_it(self):
        s = session("event:seed", "I want to book a haircut", "cancel")
        self.assertEqual(s.last_step.text, flow.STOPPED_TEXT)
        self.assertIsNone(s.store.load().brief)
        self.assertEqual((own(s)["status"], s.backend.changes), ("confirmed", 0))


class GenericBookRequestTests(unittest.TestCase):
    def test_generic_requests_start_the_service_choice(self):
        for text in ("I'd like to book an appointment", "book an appointment", "I want to book",
                     "Hi, I would like to make a booking please", "I'd like to book an appointment."):
            s = session(text)
            step = s.last_step
            self.assertIsNotNone(step, text)
            self.assertEqual((step.kind, step.reply, step.button_text), ("ask", "list", "Choose service"), text)
            self.assertIn("Which service would you like to book?", step.text)
            self.assertEqual(s.store.load().brief["stage"], "service")
            self.assertNotIn("**", step.text)

    def test_it_is_the_same_step_as_the_menu_book_button(self):
        a = session("book an appointment").last_step
        s = sandbox.FlowSession(TODAY, configuration=ON)
        b = flow.start_new(s.context())
        self.assertEqual((a.text, a.sections), (b.text, b.sections))

    def test_requests_that_name_something_else_are_left_to_the_normal_bot(self):
        s = session("I want to book a massage")
        self.assertIsNone(s.last_step)
        self.assertFalse(flow.generic_booking_request("book an appointment tomorrow"))
        self.assertFalse(flow.generic_booking_request("cancel my appointment"))
        self.assertFalse(flow.generic_booking_request("how much is an appointment?"))


class MarkdownToWhatsAppTests(unittest.TestCase):
    def test_bold_is_converted_and_stray_markers_are_removed(self):
        convert = whatsapp_service.markdown_to_whatsapp
        self.assertEqual(convert("**Free demo call**"), "*Free demo call*")
        self.assertEqual(convert("1. **Free demo call** (30 min)\n2. **Intro** (15 min)"),
                         "1. *Free demo call* (30 min)\n2. *Intro* (15 min)")
        self.assertEqual(convert("stray ** marker"), "stray  marker")
        self.assertEqual(convert("**open bold"), "open bold")
        self.assertEqual(convert("already *bold* and _italic_"), "already *bold* and _italic_")
        self.assertEqual(convert("2 * 3 = 6"), "2 * 3 = 6")
        self.assertEqual(convert(""), "")
        self.assertEqual(convert(None), "")

    def test_the_ai_reply_sender_converts_before_sending(self):
        from unittest.mock import patch
        from platform_admin import routes

        seen = {}

        def fake(settings, **kwargs):
            seen["text"] = kwargs["text"]
            return "wamid.fake"

        with patch.object(routes, "_send_ai_text", side_effect=fake):
            routes._send_ai_reply(None, channel={}, phone_number_id="1", tenant_id="t",
                                  recipient="+254700000001", text="We offer **Free demo call**")
        self.assertEqual(seen["text"], "We offer *Free demo call*")


class SpawnKeywordTests(unittest.TestCase):
    """The staff alert template setup never started: ``_spawn`` rejected ``channel=`` (TypeError)."""

    def setUp(self):
        starter_templates._staff_alert_checked.clear()
        self.addCleanup(starter_templates._staff_alert_checked.clear)

    def test_spawn_forwards_keyword_arguments_to_the_thread(self):
        import threading
        seen, done = [], threading.Event()

        def work(a, b=None):
            seen.append((a, b))
            done.set()

        starter_templates._spawn(work, 1, b=2)
        self.assertTrue(done.wait(5))
        self.assertEqual(seen, [(1, 2)])

    def test_background_check_calls_ensure_staff_alert_with_the_channel_once_an_hour(self):
        from unittest.mock import patch
        channel = {"id": "fake-channel-1", "waba_id": "1234567"}
        calls = []
        with patch.object(starter_templates, "_spawn", side_effect=lambda f, *a, **k: f(*a, **k)), \
                patch.object(starter_templates, "ensure_staff_alert",
                             side_effect=lambda *a, **k: calls.append((a, k))):
            self.assertTrue(starter_templates.ensure_staff_alert_in_background("settings", "tenant-x", channel=channel))
            self.assertFalse(starter_templates.ensure_staff_alert_in_background("settings", "tenant-x", channel=channel))
            self.assertTrue(starter_templates.ensure_staff_alert_in_background("settings", "tenant-x"))
        self.assertEqual(calls, [(("settings", "tenant-x"), {"channel": channel}),
                                 (("settings", "tenant-x"), {"channel": None})])

    def test_the_real_thread_path_runs_ensure_staff_alert_with_the_channel(self):
        import threading
        from unittest.mock import patch
        channel = {"id": "fake-channel-2", "waba_id": "1234567"}
        done, got = threading.Event(), []

        def fake(*args, **kwargs):
            got.append((args, kwargs))
            done.set()

        with patch.object(starter_templates, "ensure_staff_alert", side_effect=fake):
            self.assertTrue(starter_templates.ensure_staff_alert_in_background("settings", "tenant-y", channel=channel))
            self.assertTrue(done.wait(5))
        self.assertEqual(got, [(("settings", "tenant-y"), {"channel": channel})])


if __name__ == "__main__":
    unittest.main()
