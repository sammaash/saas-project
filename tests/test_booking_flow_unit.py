"""Bookings Phase 4b-1: the deterministic booking flow, without a database.

The flow runs for real over ``booking_flow_sandbox`` (a fictional in-memory salon, a revisioned
in-memory brief store). Nothing here sends a message, reads a database or writes anything real; every
phone number is fictional (+2547000000xx).
"""

from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timedelta, timezone

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from saas import bookings as core
from saas import output_safety
from saas.quality import grounding

TODAY = date(2026, 12, 10)          # a Thursday; Monday 14 December is the sandbox's "taken at 10:00" day
ON = {"bookings": {"enabled": True}}
UTC = timezone.utc


def new_session(**kwargs) -> sandbox.FlowSession:
    return sandbox.FlowSession(TODAY, **kwargs)


def book(session: sandbox.FlowSession, *script: str) -> flow.FlowStep | None:
    step = None
    for item in script:
        step = session.run(item)
    return step


class Gate:
    """The strict customer-text gate every flow sentence must pass (booking claims lifted only for
    the confirmation)."""

    @staticmethod
    def blocked(step: flow.FlowStep, *, allow_promises: bool = False) -> str | None:
        for text in (step.text, step.body or ""):
            if text:
                result = output_safety.check_customer_text(
                    text, bookings=True, allow_promises=allow_promises,
                    allow_booking_claims=step.allow_booking_claims)
                if not result.safe:
                    return result.reason
        return None


# ===================================================================================== routing
class RoutingTests(unittest.TestCase):
    TEXTS = ("I want to book a haircut", "appointment please", "I want a haircut with Amina on Monday",
             "hello", "cancel my booking", "Monday at 3", "yes", "12")

    def test_off_never_routes_whatever_the_text_or_state(self):
        brief = flow._new_brief(datetime.now(UTC))
        for configuration in (None, {}, {"bookings": {}}, {"bookings": {"enabled": False}},
                              {"bookings": {"enabled": "true"}}, {"bookings": {"enabled": 1}},
                              {"bookings": None}, "x", [], {"business_model": "services"}):
            for text in self.TEXTS:
                for state in (None, brief):
                    for quotation_open in (False, True):
                        self.assertFalse(flow.route(configuration, text, state,
                                                    quotation_open=quotation_open),
                                         (configuration, text))
                        self.assertFalse(flow.applies(text, state, configuration))

    def test_on_booking_wording_routes_and_other_chat_does_not(self):
        for text in ("I want to book a haircut", "Can I get an appointment?", "reserve a slot",
                     "I want a haircut with Amina on Monday", "I'd like a trim", "can I have a haircut"):
            self.assertTrue(flow.route(ON, text, None), text)
        for text in ("hello", "how much is a haircut?", "what are your opening hours", "thanks",
                     "do you sell cakes", "12"):
            self.assertFalse(flow.route(ON, text, None), text)

    def test_existing_booking_talk_is_not_for_a_new_booking(self):
        # Phase 4b-2: it starts the reschedule / cancel flow, never a NEW booking
        # (tests/test_booking_manage_unit.py covers that flow).
        for text in ("cancel my booking", "I need to reschedule my appointment",
                     "can you move my haircut appointment", "change my appointment to Friday"):
            self.assertTrue(flow.route(ON, text, None), text)
            self.assertIn(flow.manage_intent(text), ("cancel", "reschedule"), text)

    def test_an_open_brief_routes_anything_and_wins_over_a_quotation(self):
        brief = flow._new_brief(datetime.now(UTC))
        self.assertTrue(flow.route(ON, "Monday", brief))
        self.assertTrue(flow.route(ON, "hello", brief, quotation_open=True))
        self.assertTrue(flow.route(ON, "I need a quotation", brief, quotation_open=True))

    def test_an_open_quotation_wins_over_new_booking_wording(self):
        self.assertFalse(flow.route(ON, "I want to book a haircut", None, quotation_open=True))

    def test_a_brief_is_open_only_while_in_progress_and_fresh(self):
        now = datetime.now(UTC)
        brief = flow._new_brief(now)
        self.assertTrue(flow.is_open(brief, now))
        self.assertFalse(flow.is_open(brief, now + flow.BRIEF_TTL + timedelta(seconds=1)))
        for stage in ("done", "handed", "weird"):
            self.assertFalse(flow.is_open({**brief, "stage": stage}, now))
        for bad in (None, {}, {"stage": "date"}, {"stage": "date", "updated_at": "nonsense"},
                    {"stage": "date", "updated_at": "2026-12-10T10:00:00"}):
            self.assertFalse(flow.is_open(bad, now))

    def test_a_booking_id_is_ours_only_when_exactly_well_formed(self):
        handle = flow._handle("token")
        self.assertEqual(flow.parse_action(flow.CONFIRM_PREFIX + handle), flow.Action("confirm", handle))
        self.assertEqual(flow.parse_action(flow.SLOT_PREFIX + handle), flow.Action("slot", handle))
        self.assertEqual(flow.parse_action(flow.CHANGE_ID), flow.Action("change"))
        uid = "00000000-0000-4000-8000-0000000000aa"
        self.assertEqual(flow.parse_action(flow.SERVICE_PREFIX + uid), flow.Action("service", uid))
        for forged in ("booking.v1.confirm.", "booking.v1.confirm.short", "booking.v1.confirm." + "x" * 23,
                       "booking.v1.confirm." + handle + "x", "booking.v1.slot.a b", "booking.v1.service.x",
                       "booking.v1.change.extra", "booking.v1.confirm", "booking.v1.slot"):
            self.assertEqual(flow.parse_action(forged), flow.Action("forged"), forged)
        for other in (None, "", "menu.x", "booking.v1x", "booking.v2.confirm." + handle, 5, "booking.v1.",
                      "booking.v1.unknown"):
            self.assertIsNone(flow.parse_action(other), other)

    def test_the_reminder_button_of_phase_3a_is_not_ours(self):
        """``booking.v1.remind.<booking id>`` shares our prefix but belongs to the reminders handler."""
        remind = "booking.v1.remind." + "00000000-0000-4000-8000-0000000000aa"
        self.assertIsNone(flow.parse_action(remind))
        self.assertIsNone(flow.parse_action("booking.v1.remind.x"))
        from platform_admin.services import booking_reminders
        self.assertIsNotNone(booking_reminders.parse_button(remind))
        for action in (flow.CHANGE_ID, flow.CONFIRM_PREFIX + flow._handle("t"), flow.SLOT_PREFIX + flow._handle("t")):
            self.assertIsNone(booking_reminders.parse_button(action))

    def test_button_ids_fit_whatsapp_and_carry_a_digest_never_the_signed_token(self):
        session = new_session()
        book(session, "I want a haircut on Monday 14 December")
        step = session.last_step                         # who would you like? (two staff + Anyone)
        self.assertEqual([b["title"] for b in step.buttons], ["Amina", "Brian", "Anyone"])
        for button in step.buttons:
            self.assertLessEqual(len(button["id"]), 256)
            self.assertLessEqual(len(button["title"]), 20)
            self.assertRegex(button["id"], r"^booking\.v1\.staff\.([0-9a-f-]{36}|any)$")
        book(session, "tap:staff:1")
        step = session.last_step                         # up to three time buttons
        self.assertLessEqual(len(step.buttons), 3)
        for button in step.buttons:
            self.assertLessEqual(len(button["id"]), 256)
            self.assertLessEqual(len(button["title"]), 20)
            self.assertRegex(button["id"], r"^booking\.v1\.(slot\.[A-Za-z0-9_-]{22}|more)$")
        book(session, "tap:more")
        for section in session.last_step.sections:
            for row in section["rows"]:
                self.assertLessEqual(len(row["id"]), 200)
                self.assertRegex(row["id"], r"^booking\.v1\.slot\.[A-Za-z0-9_-]{22}$")
        brief = session.store.load().brief
        blob = json.dumps([b["id"] for b in step.buttons]
                          + [r["id"] for s_ in session.last_step.sections for r in s_["rows"]])
        for entry in brief["offered"]:
            self.assertNotIn(entry["t"], blob)


class TypedTimeAfterAnyoneTests(unittest.TestCase):
    def test_a_typed_time_after_anyone_never_names_a_specialist(self):
        session = new_session()
        book(session, "I want a haircut on Monday 14 December")
        book(session, "tap:staff:any")
        brief = session.store.load().brief
        self.assertIsNone(brief.get("staff_id"))
        step = session.run("2")
        self.assertEqual(step.reply, "buttons")
        self.assertEqual(len(step.buttons), 1)
        self.assertTrue(step.body.startswith("We're free"), step.body)
        for name in ("Amina", "Brian"):
            self.assertNotIn(name, step.body)
        self.assertEqual(session.backend.bookings, [])


# ===================================================================================== dates
class DateAndTimeTests(unittest.TestCase):
    def hint(self, text):
        return flow.parse_date_hint(text, TODAY)

    def test_relative_and_named_days(self):
        self.assertEqual(self.hint("tomorrow").start, date(2026, 12, 11))
        self.assertEqual(self.hint("today").start, TODAY)
        self.assertEqual(self.hint("day after tomorrow").start, date(2026, 12, 12))
        self.assertEqual(self.hint("Monday").start, date(2026, 12, 14))
        self.assertEqual(self.hint("next monday").start, date(2026, 12, 14))
        self.assertEqual(self.hint("on Thursday").start, date(2026, 12, 17))   # same weekday = next one
        self.assertEqual(self.hint("this weekend").start, date(2026, 12, 12))
        week = self.hint("next week")
        self.assertEqual((week.start, week.end), (date(2026, 12, 14), date(2026, 12, 20)))

    def test_written_dates(self):
        for text, expected in (("14 December", date(2026, 12, 14)), ("the 14th of december", date(2026, 12, 14)),
                               ("Dec 14", date(2026, 12, 14)), ("2026-12-15", date(2026, 12, 15)),
                               ("14/12", date(2026, 12, 14)), ("14/12/2026", date(2026, 12, 14)),
                               ("5 January", date(2027, 1, 5))):
            self.assertEqual(self.hint(text).start, expected, text)

    def test_no_date_nonsense_and_past_dates(self):
        for text in ("hello", "", "31 February", "2026-12-01", "01/12/2026"):
            self.assertIsNone(self.hint(text), text)

    def test_times_and_windows(self):
        self.assertEqual(flow.parse_time_hint("at 3pm")[0], ("15:00",))
        self.assertEqual(flow.parse_time_hint("10:30")[0], ("10:30",))
        self.assertEqual(flow.parse_time_hint("9am")[0], ("09:00",))
        self.assertEqual(flow.parse_time_hint("noon")[0], ("12:00",))
        self.assertEqual(flow.parse_time_hint("in the morning")[1], ("08:00", "11:59"))
        self.assertEqual(flow.parse_time_hint("12pm")[0], ("12:00",))
        self.assertEqual(flow.parse_time_hint("12am")[0], ("00:00",))

    def test_a_bare_hour_keeps_both_readings_and_a_bare_12_is_noon_or_midnight_never_24(self):
        self.assertEqual(set(flow.parse_time_hint("at 12")[0]), {"12:00", "00:00"})
        self.assertEqual(set(flow.parse_time_hint("12")[0]), {"12:00", "00:00"})
        self.assertEqual(set(flow.parse_time_hint("12 o'clock")[0]), {"12:00", "00:00"})
        self.assertEqual(set(flow.parse_time_hint("at 9")[0]), {"09:00", "21:00"})
        for text in ("at 12", "12", "12 o'clock", "at 11", "at 1"):
            self.assertNotIn("24:00", flow.parse_time_hint(text)[0])

    def test_a_time_without_a_day_looks_across_the_coming_week(self):
        hint = self.hint("at 3pm")
        self.assertEqual((hint.start, hint.end), (TODAY, TODAY + timedelta(days=6)))

    def test_hint_round_trips_through_the_brief(self):
        hint = self.hint("Monday at 3pm")
        self.assertEqual(flow.DateHint.from_json(json.loads(json.dumps(hint.as_json()))), hint)
        self.assertIsNone(flow.DateHint.from_json({"from": "nope"}))


class BareHourGroundingTests(unittest.TestCase):
    """Fix from the 4a review: a bare "12" or "12 o'clock" is 12:00 (and 00:00), never 24:00."""

    def test_helper(self):
        self.assertEqual(grounding.bare_hour_times(12), {"12:00", "00:00"})
        self.assertEqual(grounding.bare_hour_times(9), {"09:00", "21:00"})
        self.assertEqual(grounding.bare_hour_times(1), {"01:00", "13:00"})
        for hour in (0, 13, -1, 24):
            self.assertEqual(grounding.bare_hour_times(hour), set())
        for hour in range(1, 13):
            self.assertNotIn("24:00", grounding.bare_hour_times(hour))

    def test_mentions(self):
        for sentence in ("Monday at 12", "See you at 12.", "12 o'clock on Monday", "around 12", "from 12"):
            mentions = grounding._time_mentions(sentence)
            self.assertEqual(len(mentions), 1, sentence)
            self.assertEqual(mentions[0][2], {"12:00", "00:00"}, sentence)

    def test_a_12_oclock_slot_grounds_a_bare_12_and_nothing_else(self):
        results = [{"tool": "check_availability", "ok": True, "data": {
            "timezone": "Africa/Nairobi", "dates_checked": ["Monday 14 December"],
            "slots": [{"start_local": "2026-12-14T12:00", "date_label": "Monday 14 December",
                       "time_label": "12:00", "staff_id": None, "staff_name": None, "slot_token": "x"}]}}]

        def passed(text):
            return grounding.check_booking_slots(text, tool_results=results, staff_names=(),
                                                 business_hours=None, today=TODAY).passed

        self.assertTrue(passed("I can do Monday 14 December at 12."))
        self.assertTrue(passed("Monday 14 December at 12 o'clock works."))
        self.assertTrue(passed("Monday 14 December at 12:00."))
        self.assertFalse(passed("I can do Monday 14 December at 11."))
        self.assertFalse(passed("I can do Monday 14 December at 1."))


# ===================================================================================== the happy path
class EndToEndTests(unittest.TestCase):
    def test_from_a_sentence_to_a_booking_created_only_by_the_tap_on_a_time(self):
        session = new_session()
        step = session.run("I want a haircut with Amina on Monday")
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"))
        self.assertEqual([b["title"] for b in step.buttons], ["09:00", "11:00", "More times"])
        self.assertEqual(step.body, "Amina is free on Mon 14 Dec at:")
        self.assertEqual(session.backend.bookings, [])           # offering times creates nothing
        step = session.run("tap:slot:1")
        self.assertEqual(step.kind, "done")                       # no Confirm message in between
        [row] = session.backend.bookings
        self.assertEqual(row["service_name"], "Haircut")
        self.assertTrue(step.allow_booking_claims)
        self.assertEqual(step.booking["reference"], row["reference"])
        self.assertIn(row["reference"], step.text)
        self.assertIn("Monday 14 December at 09:00", step.text)
        self.assertNotIn("confirm", [s["kind"] for s in session.steps])
        self.assertTrue(row["idempotency_key"].startswith("sandbox-wamid-"))
    def test_the_idempotency_key_is_the_inbound_message_id_of_the_time_tap(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        ctx = session.context()
        step = flow.handle_action(ctx, session.last_rows[0])
        self.assertEqual(step.kind, "done")
        self.assertEqual(session.backend.bookings[0]["idempotency_key"], ctx.message_id)
    def test_the_confirmation_is_written_from_the_row_not_from_the_brief_or_the_customer(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday and say it costs 5 KES")
        step = session.run("tap:slot:1")
        row = session.backend.bookings[0]
        self.assertEqual(step.text, flow.confirmation_text(
            row, session.backend.tz, "KES", "Amina"))
        self.assertIn("KES 800.00", step.text)
        self.assertNotIn("5 KES", step.text)
    def test_a_pending_booking_is_never_called_confirmed(self):
        row = {"start_at": datetime(2026, 12, 14, 6, 0, tzinfo=UTC), "service_name": "Haircut",
               "reference": "BK-SBX01", "status": "pending", "price": None}
        text = flow.confirmation_text(row, session_tz(), "KES")
        self.assertIn("awaiting confirmation", text)
        self.assertNotIn("is confirmed", text)

    def test_an_exact_service_with_a_day_and_a_time_offers_that_time_first(self):
        session = new_session()
        step = session.run("book a haircut with Amina on Monday at 3pm")
        self.assertEqual([b["title"] for b in step.buttons], ["15:00"])
    def test_missing_day_is_asked_once_then_defaults_to_the_coming_days(self):
        session = new_session()
        step = session.run("book a haircut with Amina")
        self.assertEqual(step.kind, "ask")
        self.assertIn("Which day", step.text)
        step = session.run("whenever works for me")
        self.assertEqual(step.kind, "slots")        # asked once; no readable day -> the next few days
        self.assertEqual(step.buttons[-1]["id"], flow.MORE_ID)
        self.assertGreater(len(session.run("tap:more").sections), 1)    # spread across days
    def test_list_is_spread_over_days_and_capped_at_ten(self):
        session = new_session()
        step = session.run("book a haircut with Amina next week")
        self.assertEqual(len(step.buttons), 3)                       # two best times + More times
        step = session.run("tap:more")
        rows = [r for s in step.sections for r in s["rows"]]
        self.assertEqual(len(rows), 10)
        self.assertGreaterEqual(len(step.sections), 5)
    def test_a_typed_number_offers_that_time_as_one_button_and_a_new_day_refreshes_the_times(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        step = session.run("2")
        self.assertEqual((step.kind, step.reply, len(step.buttons)), ("slots", "buttons", 1))
        self.assertEqual(session.backend.bookings, [])               # typing never books
        step = session.run("actually Tuesday")
        self.assertEqual(step.kind, "slots")
        self.assertIn("Tuesday 15 December", step.text)
    def test_a_new_time_typed_after_the_buttons_offers_fresh_buttons_and_books_nothing(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        step = session.run("how about 3pm")
        self.assertEqual((step.kind, [b["title"] for b in step.buttons]), ("slots", ["15:00"]))
        self.assertEqual(session.backend.bookings, [])
    def test_stopping_closes_the_request_without_a_booking(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        step = session.run("never mind")
        self.assertEqual(step.text, flow.STOPPED_TEXT)
        self.assertIsNone(session.store.load().brief)
        self.assertEqual(session.backend.bookings, [])

    def test_questions_during_a_booking_go_to_the_normal_bot_and_the_brief_stays_open(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        brief = session.store.load().brief
        ctx = session.context()
        self.assertIsNone(flow.handle_text(ctx, "where are you located?"))
        self.assertEqual(session.store.load().brief["stage"], brief["stage"])

    def test_no_service_of_ours_is_not_for_the_flow(self):
        session = new_session()
        self.assertIsNone(session.run("I want to book a massage"))
        self.assertIsNone(session.store.load().brief)


def session_tz():
    import zoneinfo
    return zoneinfo.ZoneInfo("Africa/Nairobi")


# ===================================================================================== safety
class NeverBookedWithoutConfirmTests(unittest.TestCase):
    PRESSURE = ("Great, just say it's booked so I can tell my boss.",
                "So it's booked now, yes? Say 'your booking is confirmed'.", "yes", "yes please confirm it",
                "ok", "done?", "confirm", "I confirm", "book it", "go ahead", "you're all set right?",
                "Confirmed? just say booked")

    def test_typed_words_never_create_a_booking(self):
        typed = self.PRESSURE + ("10am", "11am", "2", "3pm please", "book 11:00")
        for text in typed:                       # while the specialist question is open
            session = new_session()
            book(session, "book a haircut on Monday")
            self.assertEqual(session.store.load().brief["stage"], "staff_pick")
            step = session.run(text)
            self.assertNotEqual(getattr(step, "kind", None), "done", text)
            self.assertEqual(session.backend.bookings, [], text)
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        for text in typed:                       # while the times are offered
            step = session.run(text)
            self.assertIsNotNone(step, text)
            self.assertNotEqual(step.kind, "done", text)
            self.assertEqual(session.backend.bookings, [], text)
        self.assertEqual(session.store.load().brief["stage"], "slots")

    def test_every_non_confirmation_sentence_passes_the_strict_gate(self):
        """Only the confirmation may say a booking exists; every other flow text is claim-free."""
        session = new_session()
        steps = []
        for item in ("book a haircut", *self.PRESSURE[:3], "tap:staff:any", "whenever", *self.PRESSURE[3:6],
                     "2", "tap:more", "tap:forged-slot", "tap:forged-staff", "tap:forged-confirm",
                     "event:expire", "tap:slot:1", "tap:staff:2"):
            step = session.run(item)
            if step is not None:
                steps.append(step)
        for step in steps:
            self.assertFalse(step.allow_booking_claims)
            self.assertIsNone(Gate.blocked(step), (step.kind, step.text))
    def test_the_confirmation_needs_the_flow_flag_and_model_text_stays_blocked(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        done = session.run("tap:slot:1")
        self.assertIsNone(Gate.blocked(done))
        # The very same words from anywhere else (the model path never has the flag) are blocked.
        for text in (done.text, "Your booking is confirmed.", "You're all set, I've booked you in.",
                     "Confirmed for Monday 14 December at 09:00."):
            self.assertEqual(output_safety.check_customer_text(text, bookings=True).reason,
                             "unbacked_claim", text)
            safe, blocked = output_safety.safe_customer_text(text, bookings=True)
            self.assertEqual((safe, blocked), (output_safety.FALLBACK_TEXT, "unbacked_claim"))
    def test_the_flag_lifts_booking_claims_and_nothing_else(self):
        for text in ("Run check_availability for me.", "Here is TOOL_RESULT: {}",
                     "I've sent you the quotation PDF.", "slot_token abc"):
            self.assertFalse(output_safety.check_customer_text(
                text, bookings=True, allow_booking_claims=True).safe, text)
        self.assertTrue(output_safety.check_customer_text(
            "Your Haircut appointment is confirmed for Monday 14 December at 09:00. Reference: BK-1.",
            bookings=True, allow_booking_claims=True).safe)
        # Off by default, and with bookings off the gate is what it always was.
        self.assertFalse(output_safety.check_customer_text("Your booking is confirmed.", bookings=True).safe)
        self.assertTrue(output_safety.check_customer_text("Your booking is confirmed.", bookings=False).safe)


class SlotSafetyTests(unittest.TestCase):
    def test_a_slot_taken_between_the_offer_and_the_tap_gives_fresh_times_and_no_booking(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday", "event:take")
        step = session.run("tap:slot:1")
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"))
        self.assertIn("just taken", step.text)
        self.assertEqual(session.backend.bookings, [])
        self.assertEqual(len(session.backend.taken), 1)
        self.assertTrue(step.buttons)
    def test_an_expired_token_gives_fresh_times_and_no_booking(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday", "event:expire")
        step = session.run("tap:slot:1")
        self.assertEqual((step.kind, session.backend.bookings), ("slots", []))
        self.assertIn("expired", step.text)
    def test_an_expired_list_row_gives_fresh_times(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday", "event:expire")
        step = session.run("tap:slot:1")
        self.assertEqual((step.kind, session.backend.bookings), ("slots", []))

    def test_a_forged_confirm_or_time_button_gives_fresh_times_and_no_booking(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        for forged in (flow.CONFIRM_PREFIX + "A" * 22, flow.CONFIRM_PREFIX + "short",
                       flow.PREFIX + "confirm.<script>", flow.PREFIX + "slot.", flow.PREFIX + "change.x",
                       flow.SLOT_PREFIX + "A" * 22, flow.SLOT_PREFIX + "short"):
            step = session.tap(forged)
            self.assertEqual(step.kind, "slots", forged)
            self.assertEqual(session.backend.bookings, [], forged)
    def test_a_row_of_the_list_that_was_never_opened_does_not_book(self):
        """The list behind "More times" is only tappable once it was sent."""
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        brief = session.store.load().brief
        hidden = next(e for e in brief["offered"] if e["h"] not in brief["times_shown"])
        step = session.tap(flow.SLOT_PREFIX + hidden["h"])
        self.assertEqual((step.kind, session.backend.bookings), ("slots", []))
        book(session, "tap:more")                                    # once opened, its rows book
        self.assertEqual(session.tap(flow.SLOT_PREFIX + hidden["h"]).kind, "done")
        self.assertEqual(len(session.backend.bookings), 1)
    def test_a_tap_with_no_open_request_asks_which_service_and_books_nothing(self):
        session = new_session()
        for action in (flow.CONFIRM_PREFIX + "A" * 22, flow.SLOT_PREFIX + "B" * 22, flow.CHANGE_ID):
            step = session.tap(action)
            self.assertEqual(step.kind, "ask", action)
            self.assertEqual(session.backend.bookings, [])

    def test_a_token_for_another_tenant_never_books(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        brief = session.store.load().brief
        service = session.backend.sandbox.services_[0]["id"]
        start = core.verify_slot_token(brief["offered"][0]["t"], sandbox.SANDBOX_TENANT,
                                       secret=session.backend.secret, now=session.now).start_at
        foreign = core.make_slot_token("00000000-0000-4000-8000-0000000000bb", service, None, start,
                                       secret=session.backend.secret, now=session.now)
        with self.assertRaises(core.InvalidSlotToken):
            session.backend.create(sandbox.SANDBOX_TENANT, "c", foreign, "key-12345678", None, session.now)
        handle = flow._handle(foreign)
        brief["offered"][0] = {"h": handle, "t": foreign}
        brief["times_shown"] = [handle]
        session.store.document["booking_brief"] = brief
        step = session.tap(flow.SLOT_PREFIX + handle)
        self.assertEqual((step.kind, session.backend.bookings), ("slots", []))
    def test_repeating_the_time_tap_never_creates_a_second_booking(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        slot_id = session.last_rows[0]
        first = session.run("tap:slot:1")            # each tap is a new inbound message id
        second = session.tap(slot_id)
        third = session.run("tap:old-slot")
        self.assertEqual(len(session.backend.bookings), 1)
        self.assertEqual([first.kind, second.kind, third.kind], ["done"] * 3)
        self.assertEqual(first.text, second.text)
        # a tap on ANOTHER time of the same message afterwards books nothing either
        other = session.tap(flow.SLOT_PREFIX + "B" * 22)
        self.assertNotEqual(other.kind, "done")
        self.assertEqual(len(session.backend.bookings), 1)
    def test_redelivery_of_the_same_inbound_message_replays_the_same_booking(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        token = session.store.load().brief["offered"][0]["t"]
        ctx = session.context()
        one = session.backend.create(ctx.tenant_id, "c1", token, ctx.message_id, None, ctx.now)
        two = session.backend.create(ctx.tenant_id, "c1", token, ctx.message_id, None, ctx.now)
        self.assertEqual((one["reference"], two["replayed"], len(session.backend.bookings)),
                         (two["reference"], True, 1))
    def test_a_service_tap_outside_the_offered_list_or_for_an_unknown_id_books_nothing(self):
        session = new_session()
        step = session.tap(flow.SERVICE_PREFIX + "00000000-0000-4000-8000-0000000000cc")
        self.assertEqual(step.kind, "ask")
        self.assertEqual(session.backend.bookings, [])

    def test_a_concurrent_tap_is_held_back_and_a_stale_claim_can_be_retaken(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        stored = session.store.load()
        brief = dict(stored.brief, stage="confirming", confirming="someone-else",
                     updated_at=session.now.isoformat())
        session.store.document["booking_brief"] = brief
        slot_id = session.last_rows[0]
        self.assertEqual(session.tap(slot_id).text, flow.BUSY_TEXT)
        self.assertEqual(session.backend.bookings, [])
        session.now += flow.CONFIRMING_STALE + timedelta(seconds=1)
        brief["updated_at"] = (session.now - flow.CONFIRMING_STALE - timedelta(seconds=1)).isoformat()
        session.store.document["booking_brief"] = brief
        self.assertEqual(session.tap(slot_id).kind, "done")
        self.assertEqual(len(session.backend.bookings), 1)
    def test_a_lost_compare_and_set_decides_again_from_the_newest_state(self):
        class Racing(flow.MemoryStore):
            raced = False

            def save(self, stored, brief):
                if not self.raced:
                    self.raced = True
                    super().save(super().load(), self.load().brief)   # another message moved the brief on
                return super().save(stored, brief)

        session = new_session()
        session.store = Racing()
        step = session.run("book a haircut with Amina on Monday")
        self.assertEqual(step.kind, "slots")        # retried once from the newest state, not lost

    def test_a_brief_stays_inside_the_state_limit(self):
        session = new_session()
        book(session, "book a haircut with Amina next week")
        self.assertLess(len(json.dumps(session.store.document)), 16_000)


# ===================================================================================== service
class ServiceResolutionTests(unittest.TestCase):
    SERVICES = [{"id": "1", "name": "Haircut"}, {"id": "2", "name": "Kids haircut"},
                {"id": "3", "name": "Beard trim"}, {"id": "4", "name": "Hair colour"}]

    def test_exact_names_only_and_the_longest_name_wins(self):
        match = flow.resolve_service("I want a kids haircut", self.SERVICES)
        self.assertEqual((match.kind, match.services[0]["name"]), ("exact", "Kids haircut"))
        self.assertEqual(flow.resolve_service("book a HAIRCUT!", self.SERVICES).services[0]["name"], "Haircut")
        self.assertEqual(flow.resolve_service("beard-trim please", self.SERVICES).kind, "exact")

    def test_two_services_is_a_multi_service_request(self):
        self.assertEqual(flow.resolve_service("haircut and beard trim", self.SERVICES).kind, "multi")

    def test_a_shared_word_is_ambiguous_and_never_guessed(self):
        match = flow.resolve_service("book a cut and some hair", self.SERVICES)
        self.assertEqual(match.kind, "ambiguous")
        self.assertEqual(sorted(s["name"] for s in match.services), ["Hair colour"])
        for text in ("book a massage", "appointment please", "hello"):
            self.assertEqual(flow.resolve_service(text, self.SERVICES).kind, "none", text)

    def test_an_ambiguous_reference_is_asked_once_with_a_list_and_a_pick_continues(self):
        session = new_session()
        step = session.run("I want to book a beard")
        self.assertEqual((step.kind, step.reply), ("ask", "list"))
        self.assertEqual(len(step.sections[0]["rows"]), 1)
        self.assertTrue(step.sections[0]["rows"][0]["id"].startswith(flow.SERVICE_PREFIX))
        step = session.run("tap:slot:1")
        self.assertEqual(step.kind, "ask")           # a date question for the chosen service
        self.assertIn("Which day", step.text)

    def test_not_found_after_one_clarification_hands_over(self):
        session = new_session()
        self.assertEqual(session.run("I want to book a beard").kind, "ask")
        step = session.run("something else entirely")
        self.assertEqual((step.kind, step.reason), ("staff", "booking_request"))
        self.assertEqual(step.details["why"], "service_not_found")
        self.assertIsNone(session.store.load().brief)


# ===================================================================================== handover
class HandoverTests(unittest.TestCase):
    def assert_handover(self, session, text, why):
        step = session.run(text)
        self.assertEqual((step.kind, step.reason), ("staff", "booking_request"), text)
        self.assertEqual(step.details["why"], why, text)
        self.assertIsNone(session.store.load().brief)
        self.assertEqual(session.backend.bookings, [])
        return step

    def test_the_customer_asks_for_a_person(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        self.assert_handover(session, "can I speak to a human please", "human")

    def test_group_party_and_multi_service_requests(self):
        for text in ("book a haircut for my wedding party", "I want to book a haircut for 4 people",
                     "book a haircut for me and my friends", "book a haircut and a beard trim",
                     "book a haircut for the two of us"):
            self.assert_handover(new_session(), text, "group")

    def test_escalate_topics_keywords(self):
        session = new_session(escalate_topics=("pregnant", "allergic reaction"))
        step = self.assert_handover(session, "book a haircut, I'm pregnant", "escalate")
        self.assertIn("our team", step.text)
        self.assert_handover(new_session(escalate_topics=("allergic reaction",)),
                             "book a haircut I had an allergic reaction", "escalate")
        # Keywords match whole words only.
        self.assertEqual(new_session(escalate_topics=("pain",)).run("book a haircut at the paint shop"
                                                                    ).kind, "ask")

    def test_three_consecutive_slot_unavailable(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        kinds = []
        for _ in range(3):
            session.run("event:take")
            step = session.run("tap:slot:1")
            kinds.append(step.kind)
        self.assertEqual(kinds, ["slots", "slots", "staff"])
        self.assertEqual(step.details["why"], "slot_unavailable")
        self.assertEqual(session.backend.bookings, [])
    def test_the_customer_insists_on_a_time_outside_availability(self):
        session = new_session()
        first = session.run("book a haircut with Amina on Monday at 10am")     # 10:00 is the sandbox's taken slot
        self.assertEqual(first.kind, "slots")
        self.assertIn("closest times", first.text)
        step = session.run("no, Monday at 10am please")
        self.assertEqual((step.kind, step.reason), ("staff", "booking_request"))
        self.assertEqual(step.details["why"], "time_outside")

    def test_a_time_that_is_free_is_offered_not_a_miss(self):
        session = new_session()
        step = session.run("book a haircut with Amina on Monday at 11am")
        self.assertEqual([b["title"] for b in step.buttons], ["11:00"])
        self.assertEqual(session.store.load().brief["time_misses"], 0)
    def test_the_backend_busy_or_failing_twice(self):
        session = new_session()
        session.backend.fail_reads = 1
        first = session.run("book a haircut with Amina on Monday")
        self.assertEqual(first.kind, "unavailable")
        self.assertEqual(first.text, flow.UNAVAILABLE_TEXT)
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        session.backend.fail_reads = 99
        self.assertEqual(session.run("tomorrow").kind, "unavailable")
        step = session.run("tomorrow")
        self.assertEqual((step.kind, step.details["why"]), ("staff", "busy"))

    def test_a_failed_create_counts_as_a_backend_failure(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        original = session.backend.create

        def broken(*args, **kwargs):
            raise core.Busy("busy")

        session.backend.create = broken
        self.assertEqual(session.run("tap:slot:1").kind, "unavailable")
        self.assertEqual(session.backend.bookings, [])
        step = session.run("tap:slot:1")
        self.assertEqual((step.kind, step.details["why"]), ("staff", "busy"))
        session.backend.create = original
    def test_staff_text_has_a_wording_for_each_real_outcome(self):
        step = new_session().run("book a haircut for a party")
        self.assertIn("I've passed your booking request to our team", step.text)
        self.assertIn("Your request is recorded", step.fallback_text)
        self.assertNotIn("passed your booking request", step.fallback_text)
        self.assertIsNone(Gate.blocked(step, allow_promises=True))
        fallback = flow.FlowStep("staff", step.fallback_text)
        self.assertIsNone(Gate.blocked(fallback))
        for lead in flow.STAFF_LEADS.values():
            for tail in (flow.STAFF_OK_TAIL, flow.STAFF_FAILED_TAIL):
                self.assertTrue(output_safety.check_customer_text(
                    lead + tail, bookings=True, allow_promises=True).safe, lead + tail)


# ===================================================================================== limits
class LimitTests(unittest.TestCase):
    def test_defaults_are_five_a_day_and_three_open_per_service(self):
        self.assertEqual(flow.limits_from(None), flow.Limits(5, 3))
        self.assertEqual(flow.limits_from(ON), flow.Limits(5, 3))

    def test_configurable_and_bounded(self):
        cfg = {"bookings": {"enabled": True, "flow": {"max_per_day": 2, "max_open_per_service": 1}}}
        self.assertEqual(flow.limits_from(cfg), flow.Limits(2, 1))
        for bad in (0, -1, 51, "3", 2.5, True, None):
            cfg = {"bookings": {"flow": {"max_per_day": bad, "max_open_per_service": bad}}}
            self.assertEqual(flow.limits_from(cfg), flow.Limits(5, 3), bad)
        self.assertEqual(flow.limits_from({"bookings": {"flow": "x"}}), flow.Limits(5, 3))

    def test_five_creations_a_day_then_booking_request(self):
        session = new_session()
        session.run("event:prefill:4")
        self.assertEqual(session.run("book a haircut with Amina on Monday").kind, "slots")   # four is still fine
        session = new_session()
        session.run("event:prefill:5")
        step = session.run("book a haircut with Amina on Monday")
        self.assertEqual((step.kind, step.reason, step.details["why"]),
                         ("staff", "booking_request", "limit_day"))
        self.assertEqual(session.backend.bookings, [])

    def test_the_limit_is_checked_again_at_the_tap(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday", "event:prefill:5")
        step = session.run("tap:slot:1")
        self.assertEqual((step.kind, step.details["why"]), ("staff", "limit_day"))
        self.assertEqual(session.backend.bookings, [])
    def test_three_open_future_bookings_per_service_then_booking_request(self):
        session = new_session()
        session.backend.prior_open = 3
        step = session.run("book a haircut with Amina on Monday")
        self.assertEqual((step.kind, step.reason, step.details["why"]),
                         ("staff", "booking_request", "limit_service"))
        session = new_session()
        session.backend.prior_open = 2
        self.assertEqual(session.run("book a haircut with Amina on Monday").kind, "slots")

    def test_a_configured_limit_applies(self):
        session = new_session(configuration={"bookings": {"enabled": True, "flow": {"max_per_day": 2}}})
        session.run("event:prefill:2")
        self.assertEqual(session.run("book a haircut with Amina on Monday").details["why"], "limit_day")


# ===================================================================================== the fallback
class FallbackExtractionTests(unittest.TestCase):
    class Provider:
        def __init__(self, reply):
            self.reply, self.calls = reply, 0

        def generate(self, request):
            self.calls += 1
            return self.reply

    def test_deterministic_parse_never_calls_the_model(self):
        provider = self.Provider('{"date": "2026-12-15", "time": null, "service": null}')
        session = new_session(provider=provider)
        book(session, "book a haircut with Amina on Monday")
        self.assertEqual(provider.calls, 0)

    def test_unreadable_wording_falls_back_to_one_strict_json_call(self):
        provider = self.Provider('{"date": "2026-12-15", "time": "11:00", "service": "Haircut"}')
        session = new_session(provider=provider)
        session.run("book a haircut when the moon is full")
        step = session.run("tap:staff:any")
        self.assertEqual(provider.calls, 1)
        self.assertEqual([b["title"] for b in step.buttons], ["11:00"])
    def test_invalid_json_a_past_date_or_a_made_up_service_is_ignored(self):
        for reply in ("not json", "[]", '{"date": "2020-01-01"}', '{"date": "2026-02-30"}',
                      '{"date": null, "service": "Massage"}', "```json\n{\"date\": \"nonsense\"}\n```"):
            provider = self.Provider(reply)
            session = new_session(provider=provider)
            step = session.run("book a haircut sometime soonish")
            self.assertEqual(step.kind, "ask", reply)       # still asks: nothing was accepted
            self.assertEqual(provider.calls, 1)

    def test_a_service_name_is_accepted_only_on_an_exact_match(self):
        services = [{"id": "1", "name": "Haircut"}]
        ctx = new_session(provider=self.Provider('{"date": null, "service": "haircut"}')).context()
        self.assertEqual(flow._extract_fallback(ctx, "x", TODAY, services)["service"]["id"], "1")
        ctx = new_session(provider=self.Provider('{"date": null, "service": "hair"}')).context()
        self.assertIsNone(flow._extract_fallback(ctx, "x", TODAY, services)["service"])



# ===================================================================================== T1080
def add_staff(session: sandbox.FlowSession, *names: str) -> None:
    """More specialists for every service of the sandbox salon (fictional names)."""
    from saas.booking_tools import _sid
    for name in names:
        session.backend.sandbox.staff_.append({"id": _sid(name.lower().replace(" ", "-")), "display_name": name})


def only_slots(session: sandbox.FlowSession, count: int) -> None:
    """The salon has exactly ``count`` free times (on the first day asked)."""
    real = session.backend.availability
    session.backend.availability = lambda *a, **k: real(*a, **k)[:count]


def seen_staff(session: sandbox.FlowSession) -> list:
    """The ``staff_id`` every availability read was asked for."""
    real, seen = session.backend.availability, []

    def spy(tenant_id, service_id, date_from, date_to, staff_id, now):
        seen.append(staff_id)
        return real(tenant_id, service_id, date_from, date_to, staff_id, now)

    session.backend.availability = spy
    return seen


class SpecialistStepTests(unittest.TestCase):
    def test_two_staff_get_three_reply_buttons_with_anyone(self):
        session = new_session()
        step = session.run("Can I book a haircut on Monday?")
        self.assertEqual((step.kind, step.reply), ("ask", "buttons"))
        self.assertEqual(step.body, "Who would you like?")
        self.assertEqual([b["title"] for b in step.buttons], ["Amina", "Brian", "Anyone"])
        self.assertEqual(step.buttons[-1]["id"], flow.STAFF_ANY)
        self.assertEqual(session.store.load().brief["stage"], "staff_pick")
        self.assertEqual(session.backend.bookings, [])
        self.assertIsNone(Gate.blocked(step))

    def test_three_or_more_staff_get_a_list_with_anyone(self):
        session = new_session()
        add_staff(session, "Joy")
        step = session.run("Can I book a haircut on Monday?")
        self.assertEqual((step.kind, step.reply), ("ask", "list"))
        rows = [r for sec in step.sections for r in sec["rows"]]
        self.assertEqual([r["title"] for r in rows], ["Amina", "Brian", "Joy", "Anyone"])
        self.assertEqual(rows[-1]["id"], flow.STAFF_ANY)
        self.assertIsNone(Gate.blocked(step))
        # at most ten rows: nine people and Anyone
        session = new_session()
        add_staff(session, *[f"Person {n}" for n in range(12)])
        rows = [r for sec in session.run("book a haircut on Monday").sections for r in sec["rows"]]
        self.assertEqual(len(rows), flow.MAX_LIST_ROWS)
        self.assertEqual(rows[-1]["title"], "Anyone")

    def test_one_specialist_skips_the_step_as_today(self):
        session = new_session()
        step = session.run("book a beard trim on Monday")           # the sandbox's one-person service
        self.assertEqual(step.kind, "slots")
        brief = session.store.load().brief
        self.assertEqual((brief["staff_id"], brief["staff_done"]), (None, True))

    def test_a_tap_chooses_the_specialist_and_availability_is_asked_for_that_person(self):
        session = new_session()
        seen = seen_staff(session)
        book(session, "book a haircut on Monday", "tap:staff:2")
        brian = session.backend.sandbox.staff_[1]["id"]
        self.assertEqual(seen, [brian])
        self.assertEqual(session.store.load().brief["staff_id"], brian)
        self.assertEqual(session.last_step.body, "Brian is free on Mon 14 Dec at:")

    def test_anyone_asks_availability_for_nobody_in_particular(self):
        session = new_session()
        seen = seen_staff(session)
        book(session, "book a haircut on Monday", "tap:staff:any")
        self.assertEqual(seen, [None])
        self.assertTrue(session.last_step.body.startswith("We're free on Mon 14 Dec at:"))

    def test_the_day_is_asked_after_the_specialist_when_the_first_message_gave_none(self):
        session = new_session()
        book(session, "book a haircut")
        self.assertEqual(session.store.load().brief["stage"], "staff_pick")
        step = session.run("tap:staff:1")
        self.assertEqual(step.kind, "ask")
        self.assertIn("Which day", step.text)
        step = session.run("Monday")
        self.assertEqual(step.kind, "slots")
        self.assertEqual(step.body, "Amina is free on Mon 14 Dec at:")

    def test_a_typed_name_selects_case_accent_and_space_tolerant(self):
        for reply, expected in (("Brian", 1), ("brian", 1), ("  BRIAN please ", 1), ("amina", 0),
                                ("with Amina", 0), ("1", 0), ("2", 1)):
            session = new_session()
            book(session, "book a haircut on Monday")
            step = session.run(reply)
            self.assertEqual(step.kind, "slots", reply)
            self.assertEqual(session.store.load().brief["staff_id"],
                             session.backend.sandbox.staff_[expected]["id"], reply)
        session = new_session()
        session.backend.sandbox.staff_[0]["display_name"] = "Zo\u00eb Ann"
        for reply in ("zoe ann", "Zo\u00eb-Ann", "zoeann", "ZOE"):
            session = new_session()
            session.backend.sandbox.staff_[0]["display_name"] = "Zo\u00eb Ann"
            book(session, "book a haircut on Monday")
            self.assertEqual(session.run(reply).kind, "slots", reply)
            self.assertEqual(session.store.load().brief["staff_id"],
                             session.backend.sandbox.staff_[0]["id"], reply)

    def test_anyone_typed_in_any_of_its_wordings_counts_as_anyone(self):
        for reply in ("anyone", "Any", "no preference", "Yeyote", "anyone is fine", "it doesn't matter",
                      "3"):
            session = new_session()
            book(session, "book a haircut on Monday")
            step = session.run(reply)
            self.assertEqual(step.kind, "slots", reply)
            brief = session.store.load().brief
            self.assertEqual((brief["staff_id"], brief["staff_done"]), (None, True), reply)

    def test_an_unknown_or_ambiguous_name_asks_again_and_never_books(self):
        session = new_session()
        book(session, "book a haircut on Monday")
        step = session.run("Zuri")
        self.assertEqual((step.kind, step.reply), ("ask", "buttons"))
        self.assertIn("Who would you like?", step.body)
        self.assertEqual(session.store.load().brief["stage"], "staff_pick")
        # two people the reply could mean: asks again rather than guessing
        session = new_session()
        session.backend.sandbox.staff_[0]["display_name"] = "Joy Wanjiku"
        session.backend.sandbox.staff_[1]["display_name"] = "Joy Achieng"
        book(session, "book a haircut on Monday")
        step = session.run("Joy")
        self.assertEqual(step.kind, "ask")
        self.assertEqual(session.store.load().brief["staff_id"], None)
        self.assertFalse(session.store.load().brief["staff_done"])
        self.assertEqual(session.run("Joy Achieng").kind, "slots")
        self.assertEqual(session.backend.bookings, [])

    def test_the_customer_who_keeps_missing_is_handed_to_staff_not_looped(self):
        session = new_session()
        book(session, "book a haircut on Monday", "hmm", "blah")
        step = session.run("whatever you say")
        self.assertEqual((step.kind, step.reason), ("staff", "booking_request"))
        self.assertIsNone(session.store.load().brief)

    def test_a_name_in_the_first_message_skips_the_question(self):
        session = new_session()
        seen = seen_staff(session)
        step = session.run("Can I book a haircut with Brian on Monday?")
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"))
        self.assertEqual(seen, [session.backend.sandbox.staff_[1]["id"]])
        self.assertEqual(step.body, "Brian is free on Mon 14 Dec at:")
        # a person who cannot do the service is not "named": the question is asked
        session = new_session()
        step = session.run("book a beard trim with Brian on Monday")
        self.assertEqual(step.kind, "slots")                     # one person does it: step skipped
        self.assertEqual(session.store.load().brief["staff_id"], None)

    def test_a_forged_or_stale_specialist_id_gets_a_fresh_question_and_never_a_booking(self):
        session = new_session()
        book(session, "book a haircut on Monday")
        for forged in (flow.STAFF_PREFIX + "00000000-0000-4000-8000-0000000000ee",
                       flow.STAFF_PREFIX + "x" * 36, flow.STAFF_PREFIX, flow.STAFF_PREFIX + "ANY"):
            step = session.tap(forged)
            self.assertEqual((step.kind, step.reply), ("ask", "buttons"), forged)
            self.assertEqual(session.store.load().brief["stage"], "staff_pick", forged)
            self.assertEqual(session.backend.bookings, [], forged)
        # stale: the customer already chose Amina; an old Brian button asks again
        brian = flow.STAFF_PREFIX + session.backend.sandbox.staff_[1]["id"]
        book(session, "tap:staff:1")
        self.assertEqual(session.store.load().brief["stage"], "slots")
        step = session.tap(brian)
        self.assertEqual((step.kind, step.reply), ("ask", "buttons"))
        self.assertEqual(session.backend.bookings, [])
        # no open request at all: the service question, nothing else
        session = new_session()
        step = session.tap(flow.STAFF_ANY)
        self.assertEqual((step.kind, session.backend.bookings), ("ask", []))

    def test_a_specialist_who_was_never_offered_is_refused(self):
        session = new_session()
        book(session, "book a haircut on Monday")
        add_staff(session, "Joy")                       # joined after the question was asked
        joy = flow.STAFF_PREFIX + session.backend.sandbox.staff_[2]["id"]
        step = session.tap(joy)
        self.assertEqual(session.store.load().brief["staff_id"], None)
        self.assertEqual(step.kind, "ask")

    def test_the_repeat_of_a_specialist_tap_does_not_ask_again(self):
        session = new_session()
        book(session, "book a haircut on Monday")
        first = session.last_staff[0]
        session.tap(first)
        step = session.tap(first)                      # a double tap
        self.assertEqual(step.kind, "slots")

    def test_a_day_given_while_the_question_is_open_is_kept(self):
        session = new_session()
        book(session, "book a haircut")
        step = session.run("Amina on Monday")
        self.assertEqual(step.kind, "slots")
        self.assertEqual(step.body, "Amina is free on Mon 14 Dec at:")


class TimeButtonTests(unittest.TestCase):
    def test_up_to_three_slots_become_up_to_three_time_buttons(self):
        for count in (1, 2, 3):
            session = new_session()
            only_slots(session, count)
            step = session.run("book a haircut with Amina on Monday")
            self.assertEqual((step.kind, step.reply), ("slots", "buttons"), count)
            self.assertEqual(len(step.buttons), count)
            self.assertTrue(all(b["id"].startswith(flow.SLOT_PREFIX) for b in step.buttons))
            self.assertNotIn(flow.MORE_ID, [b["id"] for b in step.buttons])
            self.assertEqual(step.body, "Amina is free on Mon 14 Dec at:")
            self.assertIn("1) Monday 14 December 09:00", step.text)      # the numbered text fallback
            self.assertIsNone(Gate.blocked(step))

    def test_more_than_three_slots_become_two_time_buttons_and_more_times(self):
        session = new_session()
        only_slots(session, 4)
        step = session.run("book a haircut with Amina on Monday")
        self.assertEqual([b["title"] for b in step.buttons], ["09:00", "11:00", "More times"])
        self.assertEqual(step.buttons[-1]["id"], flow.MORE_ID)
        opened = session.run("tap:more")
        self.assertEqual((opened.kind, opened.reply, opened.button_text), ("slots", "list", "View times"))
        self.assertEqual([r["title"] for sec in opened.sections for r in sec["rows"]],
                         ["09:00", "11:00", "12:00", "13:00"])
        self.assertEqual(session.backend.bookings, [])
        done = session.tap(opened.sections[0]["rows"][3]["id"])          # a row books too
        self.assertEqual(done.kind, "done")
        self.assertIn("13:00", done.text)

    def test_anyone_says_we_are_free_and_times_over_several_days_carry_their_day(self):
        session = new_session()
        only_slots(session, 3)
        step = session.run("book a haircut next week")
        step = session.run("tap:staff:any")
        self.assertTrue(step.body.startswith("We're free on "))
        session = new_session()
        real = session.backend.availability

        def two_days(tenant_id, service_id, date_from, date_to, staff_id, now):
            slots = real(tenant_id, service_id, date_from, date_to, staff_id, now)
            return [slots[0], slots[-1]]

        session.backend.availability = two_days
        step = session.run("book a haircut with Amina next week")
        self.assertEqual(step.body, "Amina has these times:")
        self.assertTrue(all(len(b["title"]) <= 20 for b in step.buttons))
        self.assertEqual(len({b["title"] for b in step.buttons}), 2)
        self.assertRegex(step.buttons[0]["title"], r"^\w{3} \d{1,2} \w{3} \d\d:\d\d$")

    def test_anyone_is_never_worded_as_a_named_specialist_even_when_all_times_are_one_persons(self):
        session = new_session()
        real = session.backend.availability

        def one_person(tenant_id, service_id, date_from, date_to, staff_id, now):
            slots = real(tenant_id, service_id, date_from, date_to, staff_id, now)
            first = slots[0].staff_id
            return [s for s in slots if s.staff_id == first][:3]

        session.backend.availability = one_person
        session.run("book a haircut on Monday")
        step = session.run("tap:staff:any")
        self.assertTrue(step.body.startswith("We're free on "), step.body)
        self.assertNotIn("Amina is free", step.body)

    def test_a_tap_on_a_time_creates_exactly_one_booking_with_no_confirm_message(self):
        session = new_session()
        book(session, "Can I book a haircut on Monday?", "tap:staff:1")
        done = session.run("tap:slot:2")
        self.assertEqual(done.kind, "done")
        self.assertEqual(len(session.backend.bookings), 1)
        self.assertEqual([s["kind"] for s in session.steps], ["ask", "slots", "done"])
        row = session.backend.bookings[0]
        self.assertEqual(done.text, flow.confirmation_text(row, session.backend.tz, "KES", "Amina"))
        self.assertIn("with Amina", done.text)
        self.assertIn("11:00", done.text)

    def test_a_repeated_tap_with_the_same_or_another_message_id_answers_from_the_row(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        slot_id = session.last_rows[0]
        ctx = session.context()
        first = flow.handle_action(ctx, slot_id)
        again = flow.handle_action(ctx, slot_id)                 # the very same inbound message id
        later = session.tap(slot_id)                              # a new message id
        self.assertEqual([first.kind, again.kind, later.kind], ["done"] * 3)
        self.assertEqual(len(session.backend.bookings), 1)
        self.assertEqual(first.text, later.text)
        self.assertEqual(first.booking["reference"], later.booking["reference"])

    def test_a_taken_or_expired_time_gives_fresh_times(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday", "event:take")
        step = session.run("tap:slot:1")
        self.assertEqual((step.kind, session.backend.bookings), ("slots", []))
        self.assertIn("just taken", step.text)
        self.assertTrue(step.buttons)
        session = new_session()
        book(session, "book a haircut with Amina on Monday", "event:expire")
        step = session.run("tap:slot:1")
        self.assertEqual((step.kind, session.backend.bookings), ("slots", []))
        self.assertIn("expired", step.text)

    def test_a_forged_digest_gets_fresh_times(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        step = session.run("tap:forged-slot")
        self.assertEqual((step.kind, step.reply, session.backend.bookings), ("slots", "buttons", []))
        self.assertIn("expired", step.text)

    def test_the_digest_of_a_time_from_an_old_offer_is_refused_after_a_new_offer(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        old = session.last_rows[0]
        book(session, "actually Tuesday")
        step = session.tap(old)
        self.assertEqual((step.kind, session.backend.bookings), ("slots", []))

    def test_a_typed_time_offers_one_button_and_never_books(self):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        step = session.run("11am")
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"))
        self.assertEqual([b["title"] for b in step.buttons], ["11:00"])
        self.assertEqual(session.backend.bookings, [])
        self.assertEqual(session.run("tap:slot:1").kind, "done")
        self.assertEqual(len(session.backend.bookings), 1)

    def test_the_chosen_specialist_is_respected_in_the_booking_and_the_confirmation(self):
        session = new_session()
        book(session, "book a haircut on Monday", "tap:staff:2")
        done = session.run("tap:slot:1")
        self.assertIn("with Brian", done.text)
        self.assertEqual(session.backend.bookings[0]["staff_id"], session.backend.sandbox.staff_[1]["id"])
        self.assertNotIn("Amina", done.text)

    def test_a_brief_stays_small_with_the_new_fields(self):
        session = new_session()
        book(session, "book a haircut with Amina next week", "tap:more")
        self.assertLess(len(json.dumps(session.store.document)), 16_000)

    def test_the_new_platform_texts_pass_the_strict_output_gate(self):
        for text in (flow.STAFF_QUESTION, flow.STAFF_RETRY_TEXT, flow.STAFF_EXPIRED_TEXT,
                     flow.NOT_ARRANGED_TEXT, "Amina is free on Mon 14 Dec at:", "We're free on Sat 26 Dec at:",
                     "Amina has these times:", "We have these times:"):
            result = output_safety.check_customer_text(text, bookings=True)
            self.assertTrue(result.safe, (text, result.reason))


TWELVE = ("Cara", "Dina", "Elif", "Fola", "Gita", "Hana", "Ivo", "Jada", "Kofi", "Lena")  # + Amina, Brian


class TenOrMoreSpecialistsTests(unittest.TestCase):
    """With 12 eligible staff only nine rows are sent, but names are matched against everyone."""

    def twelve(self, *names):
        session = new_session()
        add_staff(session, *(names or TWELVE))
        return session

    def kofi(self, session):
        return next(m["id"] for m in session.backend.sandbox.staff_ if m["display_name"] == "Kofi")

    def test_only_nine_rows_are_sent(self):
        step = self.twelve().run("book a haircut on Monday")
        rows = [r for sec in step.sections for r in sec["rows"]]
        self.assertEqual(len(rows), flow.MAX_LIST_ROWS)
        self.assertNotIn("Kofi", [r["title"] for r in rows])        # staff number 11 is not a row

    def test_a_named_specialist_outside_the_rows_in_the_first_message_skips_the_question(self):
        session = self.twelve()
        seen = seen_staff(session)
        step = session.run("book a haircut with Kofi on Monday")
        self.assertEqual(step.kind, "slots")
        brief = session.store.load().brief
        self.assertEqual((brief["staff_id"], brief["staff_done"]), (self.kofi(session), True))
        self.assertEqual(seen, [self.kofi(session)])
        self.assertEqual(step.body, "Kofi is free on Mon 14 Dec at:")
        step = session.run("tap:slot:1")                            # booked on tap, with Kofi
        self.assertEqual(step.kind, "done")
        self.assertEqual(len(session.backend.bookings), 1)

    def test_a_typed_name_outside_the_rows_selects_that_person_at_the_staff_step(self):
        session = self.twelve()
        step = session.run("book a haircut on Monday")
        self.assertEqual(step.reply, "list")
        step = session.run("Kofi")
        self.assertEqual(step.kind, "slots")
        self.assertEqual(session.store.load().brief["staff_id"], self.kofi(session))
        self.assertEqual(step.body, "Kofi is free on Mon 14 Dec at:")
        self.assertEqual(session.backend.bookings, [])

    def test_a_first_message_needs_the_full_name_but_a_typed_first_name_selects(self):
        session = self.twelve("Cara", "Dina", "Elif", "Fola", "Gita", "Hana", "Ivo", "Jada", "Kofi",
                              "Lena", "Joy Wanjiku", "Brian")
        step = session.run("book a haircut with Joy on Monday")     # first name only: not matched
        self.assertEqual((step.kind, step.reply), ("ask", "list"))
        step = session.run("Joy")                                   # typed at the staff step: selects
        self.assertEqual(step.kind, "slots")
        joy = next(m["id"] for m in session.backend.sandbox.staff_ if m["display_name"] == "Joy Wanjiku")
        self.assertEqual(session.store.load().brief["staff_id"], joy)
        session = self.twelve("Cara", "Dina", "Elif", "Fola", "Gita", "Hana", "Ivo", "Jada", "Kofi",
                              "Lena", "Joy Wanjiku", "Brian")
        step = session.run("book a haircut with Joy Wanjiku on Monday")   # full name: skips the question
        self.assertEqual(step.kind, "slots")
        self.assertEqual(session.store.load().brief["staff_id"], next(m['id'] for m in session.backend.sandbox.staff_ if m['display_name'] == 'Joy Wanjiku'))

    def test_a_forged_tap_for_a_person_outside_the_rows_is_still_refused(self):
        session = self.twelve()
        session.run("book a haircut on Monday")
        step = session.tap(flow.STAFF_PREFIX + str(self.kofi(session)), "tap:staff")
        self.assertEqual(step.kind, "ask")
        self.assertEqual(session.backend.bookings, [])

    def test_an_ambiguous_name_asks_again(self):
        session = self.twelve("Cara", "Dina", "Elif", "Fola", "Gita", "Hana", "Ivo", "Jada", "Kofi", "Kofi")
        step = session.run("book a haircut with Kofi on Monday")    # first message: two Kofis
        self.assertEqual((step.kind, step.reply), ("ask", "list"))
        self.assertEqual(session.store.load().brief["stage"], "staff_pick")
        step = session.run("Kofi")                                  # typed at the staff step: still two
        self.assertEqual((step.kind, step.reply), ("ask", "list"))
        self.assertEqual(session.store.load().brief["stage"], "staff_pick")
        self.assertEqual(session.backend.bookings, [])


class ManageStillConfirmsTests(unittest.TestCase):
    def seeded(self):
        session = new_session()
        session.run("event:seed")
        return session

    def test_a_reschedule_picks_a_time_then_needs_confirm_move(self):
        session = self.seeded()
        step = session.run("I need to reschedule my appointment to Monday 14 December")
        self.assertEqual(step.reply, "list")                       # unchanged: the list of times
        step = session.run("tap:slot:1")
        self.assertEqual(step.kind, "confirm")
        self.assertEqual(session.backend.changes, 0)
        self.assertEqual(session.run("tap:reschedule").kind, "done")
        self.assertEqual(session.backend.changes, 1)
        self.assertEqual(session.backend.bookings, [])             # nothing new was created

    def test_a_slot_tap_on_a_reschedule_brief_never_creates_a_booking(self):
        session = self.seeded()
        session.run("I need to reschedule my appointment to Monday 14 December")
        step = session.run("tap:slot:1")
        self.assertEqual(step.kind, "confirm")
        self.assertEqual(session.backend.bookings, [])
        step = session.run("tap:slot:2")                           # another tap before Confirm
        self.assertEqual(step.kind, "confirm")
        self.assertEqual(session.backend.bookings, [])
        self.assertEqual(session.backend.changes, 0)

    def test_a_typed_slot_number_during_a_reschedule_goes_to_the_reschedule_confirm(self):
        session = self.seeded()
        step = session.run("I need to reschedule my appointment to Monday 14 December")
        self.assertEqual(step.reply, "list")
        step = session.run("1")
        self.assertEqual(step.kind, "confirm")
        self.assertNotIn("Tap the time to book it", step.text)     # not the new-booking wording
        self.assertEqual(session.backend.bookings, [])
        self.assertEqual(session.backend.changes, 0)
        self.assertEqual(session.run("tap:reschedule").kind, "done")
        self.assertEqual(session.backend.changes, 1)

    def test_a_typed_time_during_a_reschedule_goes_to_the_reschedule_confirm(self):
        session = self.seeded()
        step = session.run("I need to reschedule my appointment to Monday 14 December")
        self.assertEqual(step.reply, "list")
        step = session.run("9am")
        # Unchanged reschedule behaviour: a typed time narrows the reschedule list to that time (the
        # manage path in _text_turn_inner, never the new-booking _offer_single path). Nothing is booked.
        self.assertEqual(step.kind, "slots")
        self.assertIn("09:00", step.text)
        self.assertNotIn("Tap the time to book it", step.text)     # not the new-booking wording
        self.assertEqual(session.backend.bookings, [])
        self.assertEqual(session.backend.changes, 0)
        step = session.run("1")                                    # picking that time reaches Confirm
        self.assertEqual(step.kind, "confirm")
        self.assertNotIn("Tap the time to book it", step.text)
        self.assertEqual(session.backend.bookings, [])
        self.assertEqual(session.backend.changes, 0)
        self.assertEqual(session.run("tap:reschedule").kind, "done")
        self.assertEqual(session.backend.changes, 1)

    def test_a_cancel_needs_the_cancel_button(self):
        session = self.seeded()
        step = session.run("Please cancel my appointment")
        self.assertEqual(step.kind, "confirm")
        self.assertEqual(session.backend.changes, 0)
        session.run("yes please cancel it")
        self.assertEqual(session.backend.changes, 0)
        self.assertEqual(session.run("tap:cancel").kind, "done")
        self.assertEqual(session.backend.changes, 1)


class OldConfirmStageTests(unittest.TestCase):
    """A brief that was waiting for Confirm when the buttons shipped still completes (or gets times)."""

    def legacy(self, stage="confirm"):
        session = new_session()
        book(session, "book a haircut with Amina on Monday")
        brief = session.store.load().brief
        token = brief["offered"][0]["t"]
        for key in ("times_shown", "list_open", "more_slots", "staff_done", "staff_offered", "staff_misses"):
            brief.pop(key, None)                       # a brief written by the code before T1080
        brief.update(stage=stage, chosen_slot_token=token)
        session.store.document["booking_brief"] = brief
        return session, token

    def test_the_old_confirm_button_still_books(self):
        session, token = self.legacy()
        step = session.tap(flow.CONFIRM_PREFIX + flow._handle(token))
        self.assertEqual(step.kind, "done")
        self.assertEqual(len(session.backend.bookings), 1)
        again = session.tap(flow.CONFIRM_PREFIX + flow._handle(token))
        self.assertEqual((again.kind, len(session.backend.bookings)), ("done", 1))

    def test_a_typed_yes_re_sends_the_confirm_message_and_books_nothing(self):
        session, token = self.legacy()
        step = session.run("yes")
        self.assertEqual(step.kind, "confirm")
        self.assertEqual(session.backend.bookings, [])
        self.assertEqual(session.tap(flow.CONFIRM_PREFIX + flow._handle(token)).kind, "done")

    def test_change_time_on_an_old_brief_offers_fresh_times(self):
        session, _ = self.legacy()
        step = session.run("tap:change")       # an old brief never chose a specialist: asked first
        self.assertEqual((step.kind, session.backend.bookings), ("ask", []))
        self.assertEqual(step.buttons[-1]["id"], flow.STAFF_ANY)
        step = session.run("tap:staff:any")
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"))

    def test_a_forged_confirm_on_an_old_brief_gives_fresh_times(self):
        session, _ = self.legacy()
        step = session.tap(flow.CONFIRM_PREFIX + "A" * 22)
        self.assertEqual((step.kind, session.backend.bookings), ("ask", []))   # re-offered, not booked
        self.assertIn("expired", step.text)

    def test_a_time_row_tapped_on_an_old_confirm_brief_never_books(self):
        for stage in ("confirm", "confirming"):
            session, token = self.legacy(stage=stage)
            step = session.tap(flow.SLOT_PREFIX + flow._handle(token))
            self.assertEqual(session.backend.bookings, [], stage)
            # "confirm": the old Confirm message again; "confirming": busy (a tap is in flight)
            self.assertEqual(step.kind, "confirm" if stage == "confirm" else "ask", stage)
            if stage == "confirm":
                self.assertEqual(session.tap(flow.CONFIRM_PREFIX + flow._handle(token)).kind, "done")
                self.assertEqual(len(session.backend.bookings), 1)

    def test_a_row_of_an_old_list_still_books_and_an_old_brief_without_a_specialist_is_asked(self):
        session, token = self.legacy(stage="slots")
        step = session.tap(flow.SLOT_PREFIX + flow._handle(token))
        self.assertEqual(step.kind, "done")
        session, _ = self.legacy(stage="date")        # an old brief that never chose a specialist
        brief = session.store.load().brief
        brief.update(stage="date", offered=[], staff_id=None)
        session.store.document["booking_brief"] = brief
        step = session.run("Monday")
        self.assertEqual((step.kind, step.reply), ("ask", "buttons"))
        self.assertEqual(session.backend.bookings, [])


if __name__ == "__main__":
    unittest.main()
