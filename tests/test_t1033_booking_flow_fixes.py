"""T1033: fixes from the bookings live test (flow side, no database).

B  an explicit cancel / move request wins over the open request, at every stage;
C  "never mind, <new request>" closes the open request and handles the rest as a fresh turn;
D  "Move again" and similar follow-ups start the manage flow for the booking just discussed;
E  honest handover wording when nobody could be alerted;
F  what the customer is agreeing to (who, the day's times, stale-button details, the guard reply).

The flow runs for real over the fictional in-memory salon of ``booking_flow_sandbox``. Nothing is
read from or written to a database; nothing is sent.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, time, timedelta, timezone

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from saas import output_safety
from saas.quality import grounding

TODAY = date(2026, 12, 10)  # a Thursday; Monday 14 December 10:00 is the sandbox's taken slot
UTC = timezone.utc


def seeded() -> sandbox.FlowSession:
    s = sandbox.FlowSession(TODAY)
    s.run("event:seed")
    return s


def brief(s):
    return s.store.load().brief


def own(s):
    return next(b for b in s.backend.existing if b["reference"] == "BK-SBX01")


def cancel_button(step):
    return step is not None and any(b["id"].startswith(flow.CANCEL_PREFIX) for b in step.buttons)


def move_button(step):
    return step is not None and any(b["id"].startswith(flow.RESCHEDULE_PREFIX) for b in step.buttons)


# ======================================================================================= B
class ExplicitActionWinsTests(unittest.TestCase):
    def reschedule_at(self, stage):
        s = seeded()
        s.run("I want to reschedule my appointment")
        self.assertEqual(brief(s)["stage"], "date")
        if stage in ("slots", "confirm"):
            s.run("Monday")
            self.assertEqual(brief(s)["stage"], "slots")
        if stage == "confirm":
            s.run("tap:slot:1")
            self.assertEqual(brief(s)["stage"], "confirm")
        self.assertEqual(brief(s)["intent"], "reschedule")
        return s

    def test_cancel_my_booking_shows_the_cancel_question_at_every_reschedule_stage(self):
        for stage in ("date", "slots", "confirm"):
            with self.subTest(stage=stage):
                s = self.reschedule_at(stage)
                step = s.run("Cancel my booking")
                self.assertTrue(cancel_button(step), step.text)
                self.assertIn("BK-SBX01", step.text)
                self.assertIn("cancel", step.text.lower())
                self.assertEqual(brief(s)["intent"], "cancel")
                self.assertEqual(brief(s)["stage"], "confirm")
                self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))
                # only the cancel button's own tap changes anything
                s.run("tap:cancel")
                self.assertEqual((s.backend.changes, own(s)["status"]), (1, "cancelled"))

    def test_the_reschedule_confirm_button_of_the_old_request_changes_nothing_after_switching(self):
        s = self.reschedule_at("confirm")
        old_move = s.last_manage_id["reschedule"]
        s.run("Cancel my booking")
        step = s.tap(old_move)
        self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))
        self.assertFalse(step.allow_booking_claims)

    def test_move_it_to_friday_starts_the_move_with_fridays_times_from_the_cancel_question(self):
        s = seeded()
        s.run("Please cancel my appointment")
        self.assertTrue(cancel_button(s.last_step))
        step = s.run("move it to Friday")
        self.assertEqual(step.kind, "slots", step.text)
        self.assertIn("Fri", step.text)
        self.assertNotIn("Mon", step.text)
        self.assertEqual(brief(s)["intent"], "reschedule")
        self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))

    def test_a_move_with_a_day_and_time_uses_that_hint_for_the_slot_offer(self):
        s = seeded()
        s.run("Please cancel my appointment")
        step = s.run("move it to Friday 10am")
        self.assertEqual(step.kind, "slots")
        self.assertIn("10:00", step.text)
        self.assertIn("Fri", step.text)

    def test_a_move_without_a_day_asks_for_one_and_changes_nothing(self):
        s = seeded()
        s.run("Please cancel my appointment")
        step = s.run("I want to reschedule instead")
        self.assertEqual(step.kind, "ask")
        self.assertEqual(brief(s)["intent"], "reschedule")
        self.assertEqual(brief(s)["stage"], "date")
        self.assertEqual(s.backend.changes, 0)

    def test_switching_works_while_the_list_of_bookings_is_open(self):
        s = sandbox.FlowSession(TODAY)
        s.run("event:seed")
        base = own(s)
        s.backend.existing.append({**base, "id": "00000000-0000-4000-8000-0000000000e1",
                                   "reference": "BK-EXT01",
                                   "start_at": base["start_at"] + timedelta(days=1)})
        s.run("I want to reschedule my appointment")
        self.assertEqual(brief(s)["stage"], "booking")
        step = s.run("actually cancel my booking")
        self.assertEqual(brief(s)["intent"], "cancel")
        self.assertIn("cancel", step.text.lower())
        self.assertEqual(s.backend.changes, 0)

    def test_messages_that_are_not_the_other_action_do_not_switch(self):
        s = seeded()
        s.run("I want to reschedule my appointment")
        s.run("Friday please")
        self.assertEqual(brief(s)["intent"], "reschedule")
        s2 = seeded()
        s2.run("Please cancel my appointment")
        s2.run("hmm what about the price?")
        self.assertEqual(brief(s2)["intent"], "cancel")
        # words for both actions are ambiguous: stay on the open request
        s3 = seeded()
        s3.run("Please cancel my appointment")
        s3.run("cancel or move it?")
        self.assertEqual(brief(s3)["intent"], "cancel")


# ======================================================================================= C
class NeverMindTests(unittest.TestCase):
    def test_never_mind_cancel_the_booking_closes_the_request_and_starts_the_cancel_flow(self):
        s = seeded()
        s.run("I want a haircut")
        self.assertEqual(brief(s)["intent"], "new")
        step = s.run("Never mind, cancel the booking")
        self.assertTrue(cancel_button(step), step.text)
        self.assertEqual(brief(s)["intent"], "cancel")
        self.assertEqual(s.backend.changes, 0)

    def test_other_leading_phrases_and_joiners(self):
        for text in ("forget it, cancel my booking", "No thanks. Cancel my appointment",
                     "never mind and cancel my booking", "leave it just cancel my booking",
                     "start over, I want to reschedule my appointment"):
            with self.subTest(text=text):
                s = seeded()
                s.run("I want a haircut")
                step = s.run(text)
                self.assertIn(brief(s)["intent"], ("cancel", "reschedule"), text)
                self.assertNotEqual(step.text, flow.STOPPED_TEXT)

    def test_never_mind_alone_still_stops(self):
        s = seeded()
        s.run("I want a haircut")
        step = s.run("never mind")
        self.assertEqual(step.text, flow.STOPPED_TEXT)
        self.assertIsNone(brief(s))

    def test_never_mind_from_inside_a_move_closes_it_then_starts_the_new_request(self):
        s = seeded()
        s.run("I want to reschedule my appointment")
        step = s.run("Never mind, cancel the booking")
        self.assertTrue(cancel_button(step))
        self.assertEqual(brief(s)["intent"], "cancel")

    def test_the_bare_word_cancel_keeps_its_meaning_inside_a_cancel_request(self):
        s = seeded()
        s.run("Please cancel my appointment")
        step = s.run("cancel")
        self.assertEqual(step.text.split("\n")[0], flow.CANCEL_REMINDER_TEXT.split("\n")[0])
        self.assertTrue(cancel_button(step))
        self.assertEqual(s.backend.changes, 0)

    def test_an_abandon_phrase_followed_by_something_else_is_a_fresh_turn_for_the_normal_bot(self):
        s = seeded()
        s.run("I want a haircut")
        self.assertIsNone(s.run("never mind, what time do you close?"))
        self.assertIsNone(brief(s))


# ======================================================================================= D
class FollowUpTests(unittest.TestCase):
    def completed_move(self):
        s = seeded()
        s.run("I want to reschedule my appointment on Monday")
        s.run("tap:slot:1")
        s.run("tap:reschedule")
        self.assertEqual(s.backend.changes, 1)
        self.assertEqual(brief(s)["stage"], "done")
        return s

    def test_move_again_after_a_completed_move_starts_the_move_for_that_booking(self):
        s = self.completed_move()
        step = s.run("Move again")
        self.assertIsNotNone(step)
        self.assertEqual(step.kind, "ask")
        self.assertEqual(brief(s)["intent"], "reschedule")
        self.assertEqual(brief(s)["reference"], "BK-SBX01")
        self.assertEqual(brief(s)["stage"], "date")
        step = s.run("Friday")
        self.assertEqual(step.kind, "slots")
        self.assertEqual(s.backend.changes, 1)  # nothing changes until the button is tapped

    def test_other_follow_ups(self):
        for text, intent in (("change it", "reschedule"), ("reschedule that one", "reschedule"),
                             ("can you move it again please", "reschedule"),
                             ("move it to Friday", "reschedule"), ("cancel that one", "cancel"),
                             ("cancel it", "cancel")):
            with self.subTest(text=text):
                s = self.completed_move()
                step = s.run(text)
                self.assertIsNotNone(step, text)
                self.assertEqual(brief(s)["intent"], intent)
                self.assertEqual(brief(s)["reference"], "BK-SBX01")

    def test_one_upcoming_booking_is_enough_without_earlier_context(self):
        s = seeded()
        step = s.run("change it")
        self.assertIsNotNone(step)
        self.assertEqual(brief(s)["intent"], "reschedule")
        self.assertEqual(brief(s)["reference"], "BK-SBX01")

    def test_several_bookings_ask_which_one(self):
        s = sandbox.FlowSession(TODAY)
        s.run("event:seed")
        base = own(s)
        for n in range(2):
            s.backend.existing.append({**base, "id": f"00000000-0000-4000-8000-00000000000{n}",
                                       "reference": f"BK-EXT0{n}",
                                       "start_at": base["start_at"] + timedelta(days=n + 1)})
        step = s.run("Move again")
        self.assertEqual((step.kind, step.reply), ("ask", "list"))
        self.assertEqual(len([r for sec in step.sections for r in sec["rows"]]), 3)
        self.assertEqual(s.backend.changes, 0)

    def test_no_booking_gets_an_honest_answer_not_silence(self):
        s = sandbox.FlowSession(TODAY)
        step = s.run("Move again")
        self.assertEqual(step.text, flow.NONE_TEXT)

    def test_a_bare_verb_is_not_a_follow_up(self):
        for text in ("cancel", "move", "change", "hello again", "move to Friday"):
            self.assertIsNone(flow.followup_intent(text), text)

    def test_cancel_follow_ups_with_one_booking_and_no_earlier_context(self):
        for text in ("cancel it", "cancel that one", "cancel the booking"):
            with self.subTest(text=text):
                s = seeded()
                step = s.run(text)
                self.assertIsNotNone(step, text)
                self.assertEqual(brief(s)["intent"], "cancel")
                self.assertEqual(brief(s)["reference"], "BK-SBX01")
                self.assertTrue(cancel_button(step))
                self.assertEqual(s.backend.changes, 0)

    def test_cancel_follow_ups_with_several_bookings_ask_which_one(self):
        for text in ("cancel it", "cancel that one", "cancel the booking"):
            with self.subTest(text=text):
                s = sandbox.FlowSession(TODAY)
                s.run("event:seed")
                base = own(s)
                s.backend.existing.append({**base, "id": "00000000-0000-4000-8000-000000000009",
                                           "reference": "BK-EXT09",
                                           "start_at": base["start_at"] + timedelta(days=1)})
                step = s.run(text)
                self.assertIsNotNone(step, text)
                self.assertEqual((step.kind, step.reply), ("ask", "list"))
                self.assertEqual(s.backend.changes, 0)

    def test_follow_ups_are_not_routed_when_bookings_are_off(self):
        for configuration in (None, {}, {"bookings": {"enabled": False}}):
            for text in ("Move again", "change it", "cancel that one"):
                self.assertFalse(flow.route(configuration, text, None), (configuration, text))

    def test_other_customers_booking_is_never_used(self):
        s = sandbox.FlowSession(TODAY, wa_id="254700000002")
        s.run("event:seed")
        s.run("Move again")
        self.assertEqual(brief(s)["reference"], "BK-SBX02")  # that customer's own booking only
        self.assertNotIn("BK-SBX01", " ".join(x["text"] for x in s.steps))


# ======================================================================================= E
class HandoverWordingTests(unittest.TestCase):
    def test_a_failed_notification_never_asks_the_customer_to_try_again(self):
        for why in flow.STAFF_LEADS:
            s = seeded()
            s.run("I want a haircut")
            step = flow._staff_step(s.context(), flow._State(s.store, s.store.load()), brief(s), why)
            self.assertEqual(step.kind, "staff")
            for text in (step.text, step.fallback_text):
                self.assertNotIn("try again", text.lower(), why)
                self.assertNotIn("couldn't reach", text.lower(), why)
            self.assertIn("recorded", step.fallback_text)
            self.assertIn("will reply in this chat", step.fallback_text)
            self.assertIn("as soon as they can", step.fallback_text)

    def test_the_wording_passes_the_strict_output_gate(self):
        for text in (flow.STAFF_FAILED_TAIL, flow.STAFF_OK_TAIL):
            result = output_safety.check_customer_text(text, bookings=True)
            self.assertTrue(result.safe, (text, result.reason))

    def test_a_handover_carries_the_reason_and_what_was_asked(self):
        s = seeded()
        step = s.run("I want a haircut for my wedding party")
        self.assertEqual(step.kind, "staff")
        self.assertEqual(step.reason, flow.REASON)
        self.assertTrue(step.request.startswith("Booking request"))


# ======================================================================================= F
def half_hour_day(s, day, start_hour=9, end_hour=18):
    """Replace availability by half-hour slots all day on ``day`` (more than ten times)."""
    from saas import bookings as core

    real = s.backend.availability

    def availability(tenant_id, service_id, date_from, date_to, staff_id, now):
        slots = []
        service = s.backend.sandbox.service(tenant_id, service_id)
        current = datetime.combine(day, time(start_hour), tzinfo=s.backend.tz)
        end = datetime.combine(day, time(end_hour), tzinfo=s.backend.tz)
        while current < end:
            start = current.astimezone(UTC)
            if date_from <= day <= date_to and start >= now + timedelta(minutes=60):
                slots.append(core._slot(tenant_id, service_id, staff_id, start,  # noqa: SLF001
                                        int(service["duration_minutes"]), s.backend.secret, now))
            current += timedelta(minutes=30)
        return slots

    s.backend.availability = availability
    return real


class WhatCustomerAgreesToTests(unittest.TestCase):
    def test_anyone_books_from_the_time_tap_and_the_assigned_specialist_is_named_afterwards(self):
        s = sandbox.FlowSession(TODAY)
        step = s.run("I want a haircut on Monday")
        self.assertEqual(step.kind, "ask")                       # who would you like?
        step = s.run("tap:staff:any")
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"))
        self.assertTrue(step.body.startswith("We're free on Mon 14 Dec at:"))
        done = s.run("tap:slot:1")
        self.assertEqual(done.kind, "done")                       # no Confirm message in between
        self.assertIn("with Amina", done.text)

    def test_a_chosen_specialist_is_named_in_the_offer_and_the_confirmation(self):
        s = sandbox.FlowSession(TODAY)
        s.run("I want a haircut")
        s.run("tap:staff:2")
        step = s.run("Monday")
        self.assertTrue(step.body.startswith("Brian is free on Mon 14 Dec at:"), step.body)
        done = s.run("tap:slot:1")
        self.assertEqual(done.kind, "done")
        self.assertIn("with Brian", done.text)
        self.assertEqual(s.backend.bookings[0]["staff_id"], s.backend.sandbox.staff_[1]["id"])

    def test_the_times_spread_over_the_day_and_two_buttons_open_the_list_of_ten(self):
        s = sandbox.FlowSession(TODAY)
        monday = date(2026, 12, 14)
        half_hour_day(s, monday)
        s.run("I want a haircut on Monday")
        step = s.run("tap:staff:any")
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"))
        self.assertEqual([b["title"] for b in step.buttons][-1], "More times")
        self.assertEqual(len(step.buttons), 3)
        self.assertEqual(step.buttons[-1]["id"], flow.MORE_ID)
        # the numbered fallback still shows the whole spread (ten times), with the invitation
        self.assertTrue(step.text.rstrip().endswith("Reply with a time, e.g. 3pm, or another day."))
        opened = s.run("tap:more")
        self.assertEqual(opened.reply, "list")
        rows = [r for sec in opened.sections for r in sec["rows"]]
        self.assertEqual(len(rows), flow.MAX_LIST_ROWS)
        titles = [r["title"] for r in rows]
        self.assertEqual(titles, sorted(titles))
        self.assertLess(titles[0], "10:00")           # morning
        self.assertGreaterEqual(titles[-1], "15:00")  # and afternoon, not only the earliest ten
        self.assertIn("Reply with a time, e.g. 3pm, or another day.", opened.body)

    def test_a_typed_time_is_honoured_on_the_same_day_and_offered_as_one_button(self):
        s = sandbox.FlowSession(TODAY)
        monday = date(2026, 12, 14)
        half_hour_day(s, monday)
        s.run("I want a haircut on Monday")
        s.run("tap:staff:any")
        step = s.run("3pm")
        self.assertEqual(step.kind, "slots")
        self.assertIn("15:00", step.text)
        self.assertIn("Mon", step.text)
        self.assertEqual(brief(s)["date_hint"]["from"], monday.isoformat())
        self.assertEqual([b["title"] for b in step.buttons], ["15:00"])
        self.assertEqual(s.backend.bookings, [])                  # typing never books

    def test_the_new_customer_texts_pass_the_strict_output_gate(self):
        for text in (flow.MORE_TIMES_TEXT, flow.CHANGED_TEXT,
                     "Please check these details:\nHaircut with the first available specialist\n"
                     "Monday 14 December at 11:00 (60 min)\n\nTap Confirm to finish, or Change time "
                     "to pick another."):
            result = output_safety.check_customer_text(text, bookings=True)
            self.assertTrue(result.safe, (text, result.reason))

    def test_the_invitation_is_not_added_when_every_time_is_shown(self):
        s = sandbox.FlowSession(TODAY)
        s.run("I want a haircut on Monday")
        step = s.run("tap:staff:any")
        self.assertNotIn("Reply with a time, e.g. 3pm", step.text.replace("\n", " ")
                         .split("Reply with the number")[0])

    def test_the_stale_button_reply_shows_the_booking_details_for_a_reschedule(self):
        s = seeded()
        s.run("I want to reschedule my appointment on Monday")
        s.run("tap:slot:1")
        own(s)["staff_id"] = s.backend.sandbox.staff_[1]["id"]  # changed by staff meanwhile
        step = s.run("tap:reschedule")
        self.assertIn(flow.CHANGED_TEXT, step.text)
        after = step.text.split(flow.CHANGED_TEXT, 1)[1]
        self.assertIn("Haircut with Brian", after)
        self.assertIn("Reference: BK-SBX01", after)
        self.assertEqual(s.backend.changes, 0)

    def test_the_stale_button_reply_shows_the_booking_details_for_a_cancel(self):
        s = seeded()
        s.run("Please cancel my appointment")
        own(s)["staff_id"] = s.backend.sandbox.staff_[1]["id"]
        step = s.run("tap:cancel")
        after = step.text.split(flow.CHANGED_TEXT, 1)[1]
        self.assertIn("Haircut with Brian", after)
        self.assertIn("Reference: BK-SBX01", after)
        self.assertEqual(s.backend.changes, 0)


class GuardReplyTests(unittest.TestCase):
    def test_a_given_day_or_time_is_not_asked_for_again(self):
        exact = "Let me show you the available times. Which service would you like?"
        for text in ("Can I get a haircut tomorrow at 3pm?", "anything free on Friday?",
                     "Is 10:30 free?", "I'd like 14 December", "what about the afternoon"):
            self.assertEqual(grounding.slot_ungrounded_text(text), exact, text)

    def test_without_a_day_the_original_question_is_kept(self):
        original = "Let me show you the available times. Which service and which day would you like?"
        for text in ("Anything free?", "", None, "what do you do"):
            self.assertEqual(grounding.slot_ungrounded_text(text), original, text)
        self.assertEqual(grounding.SLOT_UNGROUNDED_TEXT, original)

    def test_the_new_text_passes_the_output_gate(self):
        result = output_safety.check_customer_text(grounding.SLOT_UNGROUNDED_SERVICE_TEXT,
                                                   bookings=True)
        self.assertTrue(result.safe, result.reason)

    def test_the_day_is_kept_for_the_slot_offer_once_the_service_is_named(self):
        s = sandbox.FlowSession(TODAY)
        self.assertTrue(flow.seed_day_brief(s.context(), "Anything free on Monday at 3pm?"))
        step = s.run("Haircut")
        self.assertEqual(step.kind, "ask", step.text)             # who would you like?
        step = s.run("tap:staff:any")
        self.assertEqual(step.kind, "slots", step.text)
        self.assertIn("Mon", step.text)
        self.assertEqual(brief(s)["date_hint"]["times"], ["15:00"])

    def test_a_reply_that_is_not_a_service_leaves_the_normal_bot_to_answer(self):
        s = sandbox.FlowSession(TODAY)
        flow.seed_day_brief(s.context(), "Anything free on Monday?")
        self.assertIsNone(s.run("what are your opening hours"))
        self.assertIsNone(brief(s))

    def test_the_day_is_not_remembered_over_an_open_request_or_without_a_day(self):
        s = sandbox.FlowSession(TODAY)
        s.run("I want a haircut")
        self.assertFalse(flow.seed_day_brief(s.context(), "Anything free on Monday?"))
        s2 = sandbox.FlowSession(TODAY)
        self.assertFalse(flow.seed_day_brief(s2.context(), "Anything free?"))


if __name__ == "__main__":
    unittest.main()
