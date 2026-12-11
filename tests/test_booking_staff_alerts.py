"""Bookings Phase 3b (migration 0061): staff number VERIFY, new-booking alerts, daily schedule.

* unit: the migration's kind lists, the VERIFY parser, the schedule line, labels, starters;
* VERIFY (real core functions on tenant one): code, success, wrong code, lock-out, expiry, a
  number with no pending code, Bookings off, other tenants;
* scheduling: fan-out (assigned / all bookings / unverified), idempotency, cancel, number change,
  alerts off, the daily-schedule row;
* sending (real sender; only the HTTPS call to Meta is faked): the send rule (D-12), every stop
  reason, templates, failures, unknown outcomes never resent, the customer sender ignores staff rows;
* webhook and dashboard.

Everything is fictional (names, +2547000000xx-style numbers); nothing leaves the machine.
"""

from __future__ import annotations

import re
import unittest
import uuid
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from platform_admin.services import automations as am
from platform_admin.services import booking_staff_alerts as staff_sender
from platform_admin.services import bookings as bookings_service
from platform_admin.services import message_templates as mt
from platform_admin.services import whatsapp
from saas import booking_reminders as core
from saas import bookings as b
import tests.test_messaging_consent as consent_tests
from tests.saas_test_support import TENANT_ONE_STAFF_USER_ID
from tests.test_booking_reminders import SenderCase
from tests.test_bookings_dashboard import T1, DashboardCase
from tests.test_bookings_db import MON8, NOW, OWNER, BookingsDbCase, at, superuser

UTC = timezone.utc
NAIROBI = ZoneInfo("Africa/Nairobi")
REPO = Path(__file__).resolve().parent.parent
# The latest migration that rewrote the kind CHECKs (0063 added follow-up and rebook).
MIGRATION = (REPO / "db" / "migrations" / "0063_booking_followup_rebook.sql").read_text(encoding="utf-8")
NUMBER_A = "+254700000071"
NUMBER_B = "+254700000072"


def _check_list(name: str) -> list[str]:
    match = re.search(name + r"\s+check \(kind in \(([^)]*)\)\)", MIGRATION)
    assert match, name
    return re.findall(r"'([a-z0-9_]+)'", match.group(1))


# =========================================================================================== unit
class UnitTests(unittest.TestCase):
    def test_the_kind_lists_match_the_code(self):
        self.assertEqual(sorted(_check_list("booking_reminders_kind_check")),
                         sorted(core.ALL_WORK_KINDS))
        self.assertEqual(sorted(_check_list("automation_events_kind_check")),
                         sorted(["quotation_followup", "restock", *core.AUTOMATION_KINDS,
                                 *am.STAFF_KINDS]))
        self.assertEqual(am.STAFF_KINDS, (core.automation_kind("staff_new_booking"),
                                          core.DIGEST_KIND))
        self.assertNotIn("staff_daily", core.ALL_WORK_KINDS)          # D-11
        for kind in am.STAFF_KINDS:
            self.assertNotIn(kind, am.KINDS)                          # never an owner automation

    def test_verify_parser(self):
        for text, code in (("VERIFY 123456", "123456"), ("  verify 000042 ", "000042"),
                           ("Verify 999999", "999999")):
            self.assertEqual(b.parse_verify(text), code)
        for text in ("VERIFY 12345", "VERIFY 1234567", "please VERIFY 123456", "VERIFY abcdef",
                     "VERIFY 123456 now", "", None):
            self.assertIsNone(b.parse_verify(text))

    def test_schedule_line_is_one_line_and_bounded(self):
        entries = [{"start_at": at(MON8, 9 + i), "service_name": "Haircut",
                    "customer_name": f"Amina{i} Test"} for i in range(8)]
        text = staff_sender.schedule_text(entries, NAIROBI)
        self.assertTrue(text.startswith("9:00 AM Haircut (Amina0)"))
        self.assertNotIn("\n", text)
        short = staff_sender.schedule_text(entries, NAIROBI, limit=70)
        self.assertLessEqual(len(short), 70)
        self.assertRegex(short, r"; \+\d more$")
        self.assertEqual(staff_sender.schedule_text(entries[:1], NAIROBI, limit=5), "+1 more")
        messy = [{"start_at": at(MON8, 9), "service_name": "Hair\ncut\t  colour",
                  "customer_name": "Amina\nTest"}]
        self.assertEqual(staff_sender.schedule_text(messy, NAIROBI), "9:00 AM Hair cut colour (Amina)")

    def test_every_staff_reason_has_an_owner_label_and_starters_are_valid(self):
        reasons = set(staff_sender.STOP_REASONS) | {"number_not_verified", "too_late", "opted_out",
                                                    "template_unavailable", "empty_day",
                                                    "not_delivered"}
        self.assertEqual(sorted(r for r in reasons if r not in am.REASON_LABELS), [])
        for key in ("booking_staff_new_booking", "booking_staff_daily_schedule"):
            starter = mt.BOOKING_STARTERS[key]
            self.assertEqual(starter["category"], "UTILITY")
            kind = "booking_staff_new_booking" if "new" in key else "booking_staff_daily"
            names = set(mt.placeholders(starter["body_text"]))
            self.assertEqual(names - set(am.STAFF_VARIABLES[kind]), set())
            self.assertEqual(names, {v["name"] for v in starter["variables"]})
            self.assertFalse(starter["body_text"].endswith("}}"))      # Meta: not last


# ========================================================================================= VERIFY
class StaffDbCase(BookingsDbCase):
    def staff_number(self, staff_id, number, *, verified=True, alerts=True, scope="assigned_only"):
        with superuser() as cur:
            cur.execute("update public.booking_staff set wa_number = %s where id = %s",
                        (number, staff_id))
            if verified:
                cur.execute("update public.booking_staff set wa_verified_number = wa_number, "
                            "wa_verified_at = now(), receives_alerts = %s, alert_scope = %s "
                            "where id = %s", (alerts, scope, staff_id))

    def alerts_on(self, **extra):
        self.set_config(enabled=True, staff_alerts={"enabled": True, **extra})

    def staff_rows(self, booking_id=None):
        return self.rows("select staff_id::text, status, reason, wa_number_snapshot "
                         "from public.booking_reminders where tenant_id = %s and recipient_type = "
                         "'staff'" + (" and booking_id = %s" if booking_id else "") +
                         " order by staff_id", (self.TENANT, *((booking_id,) if booking_id else ())))

    def digests(self):
        return self.rows("select staff_id::text, schedule_date, status, reason, due_at "
                         "from public.booking_staff_digests where tenant_id = %s "
                         "order by schedule_date", (self.TENANT,))


class VerifyTests(StaffDbCase):
    def setUp(self):
        super().setUp()
        self.staff_number(self.s1, NUMBER_A, verified=False)

    def state(self):
        return self.rows("select wa_verified_number, wa_verify_code_hash is not null, "
                         "wa_verify_attempts, receives_alerts from public.booking_staff "
                         "where id = %s", (self.s1,))[0]

    def test_the_right_code_from_the_right_number_verifies_it(self):
        code = self.call(b.start_verification, self.s1)
        self.assertRegex(code, r"^\d{6}$")
        stored = self.rows("select wa_verify_code_hash from public.booking_staff where id = %s",
                           (self.s1,))[0][0]
        self.assertNotIn(code, stored)                           # only a hash is kept
        outcome, staff = self.call(b.verify_number, NUMBER_A, code)
        self.assertEqual((outcome, staff["id"]), ("verified", self.s1))
        self.assertEqual(self.state(), (NUMBER_A, False, 0, False))   # alerts stay off

    def test_a_wrong_code_counts_and_five_lock_the_code(self):
        code = self.call(b.start_verification, self.s1)
        wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
        for attempt in range(1, 5):
            self.assertEqual(self.call(b.verify_number, NUMBER_A, wrong)[0], "wrong_code")
            self.assertEqual(self.state()[2], attempt)
        self.assertEqual(self.call(b.verify_number, NUMBER_A, wrong)[0], "locked")
        self.assertEqual(self.state()[:2], (None, False))
        # the right code no longer works: the number has no pending code at all
        self.assertEqual(self.call(b.verify_number, NUMBER_A, code)[0], "none")

    def test_expired_other_number_other_tenant_and_bookings_off(self):
        code = self.call(b.start_verification, self.s1)
        self.assertEqual(self.call(b.verify_number, NUMBER_B, code)[0], "none")
        self.assertEqual(self.call(b.verify_number, NUMBER_A, code, tenant=self.OTHER)[0], "none")
        self.set_config(enabled=False)
        self.assertEqual(self.call(b.verify_number, NUMBER_A, code)[0], "none")
        self.set_config(enabled=True)
        with superuser() as cur:
            cur.execute("update public.booking_staff set wa_verify_expires_at = now() - "
                        "interval '1 minute' where id = %s", (self.s1,))
        self.assertEqual(self.call(b.verify_number, NUMBER_A, code)[0], "expired")
        self.assertIsNone(self.state()[0])

    def test_a_new_code_replaces_the_old_and_a_number_change_voids_it(self):
        first = self.call(b.start_verification, self.s1)
        second = self.call(b.start_verification, self.s1)
        if first != second:
            self.assertEqual(self.call(b.verify_number, NUMBER_A, first)[0], "wrong_code")
        third = self.call(b.start_verification, self.s1)
        self.call(b.update_staff, self.s1, display_name="Sam", wa_number=NUMBER_B)
        self.assertEqual(self.call(b.verify_number, NUMBER_B, third)[0], "none")

    def test_a_specialist_without_a_number_cannot_get_a_code(self):
        self.staff_number(self.s2, None, verified=False)
        with self.assertRaises(b.InvalidInput):
            self.call(b.start_verification, self.s2)


# ===================================================================================== scheduling
class SchedulingTests(StaffDbCase):
    def test_nothing_while_staff_alerts_are_off(self):
        self.staff_number(self.s1, NUMBER_A)
        self.book(at(MON8, 10))
        self.assertEqual((self.staff_rows(), self.digests()), ([], []))

    def test_the_assigned_verified_specialist_gets_an_alert_and_the_days_schedule(self):
        self.alerts_on()
        self.staff_number(self.s1, NUMBER_A)
        self.staff_number(self.s2, NUMBER_B)                      # assigned_only, not assigned
        booking = self.book(at(MON8, 10))
        self.assertEqual(self.staff_rows(), [(self.s1, "scheduled", None, NUMBER_A)])
        [(staff, day, status, _r, due)] = self.digests()
        self.assertEqual((staff, day.isoformat(), status), (self.s1, "2027-03-08", "scheduled"))
        self.assertEqual(due, at(MON8, 7, 30))
        # a second booking the same day adds an alert, not a second schedule
        self.book(at(MON8, 14))
        self.assertEqual(len(self.digests()), 1)
        # replay: nothing new
        with superuser() as cur:
            cur.execute("select count(*) from public.booking_reminders where booking_id = %s",
                        (str(booking["id"]),))
            before = cur.fetchone()[0]
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415
        from tests.saas_test_support import app_backend_test_url  # noqa: PLC0415
        with tenant_transaction(self.TENANT, app_backend_test_url()) as cur:
            core.on_created(cur, booking, True, NAIROBI, NOW)
        self.assertEqual(self.rows("select count(*) from public.booking_reminders "
                                   "where booking_id = %s", (str(booking["id"]),))[0][0], before)

    def test_all_bookings_scope_and_unverified_numbers(self):
        self.alerts_on()
        self.staff_number(self.s1, NUMBER_A, verified=False)     # unverified: dashboard only
        self.staff_number(self.s2, NUMBER_B, scope="all_bookings")
        self.book(at(MON8, 10))
        self.assertEqual(self.staff_rows(), [(self.s2, "scheduled", None, NUMBER_B)])
        self.assertEqual(self.digests(), [])                      # s1 assigned but unverified

    def test_cancel_number_change_and_alerts_off_stop_pending_rows(self):
        self.alerts_on()
        self.staff_number(self.s1, NUMBER_A)
        first = self.book(at(MON8, 10))
        self.call(b.cancel_booking, str(first["id"]), OWNER, now=NOW)
        self.assertEqual(self.staff_rows(str(first["id"])),
                         [(self.s1, "stopped", "booking_cancelled", NUMBER_A)])
        second = self.book(at(MON8 + 1, 10))
        self.call(b.update_staff, self.s1, display_name="Sam", wa_number=NUMBER_B)
        self.assertEqual(self.staff_rows(str(second["id"])),
                         [(self.s1, "stopped", "number_changed", NUMBER_A)])
        self.assertTrue(all(d[2] == "stopped" and d[3] == "number_changed" for d in self.digests()))
        self.assertEqual(self.rows("select wa_verified_number, receives_alerts from "
                                   "public.booking_staff where id = %s", (self.s1,)), [(None, False)])
        self.staff_number(self.s1, NUMBER_B)
        third = self.book(at(MON8 + 2, 10))
        self.call(b.set_staff_alerts, self.s1, receives_alerts=False, alert_scope="assigned_only")
        self.assertEqual(self.staff_rows(str(third["id"])),
                         [(self.s1, "stopped", "alerts_off", NUMBER_B)])

    def test_alerts_need_a_verified_number_and_a_move_adds_the_new_days_schedule(self):
        self.staff_number(self.s1, NUMBER_A, verified=False)
        with self.assertRaises(b.InvalidInput):
            self.call(b.set_staff_alerts, self.s1, receives_alerts=True, alert_scope="all_bookings")
        self.staff_number(self.s1, NUMBER_A, alerts=False)
        row = self.call(b.set_staff_alerts, self.s1, receives_alerts=True, alert_scope="all_bookings")
        self.assertEqual((row["receives_alerts"], row["alert_scope"]), (True, "all_bookings"))
        self.alerts_on()
        booking = self.book(at(MON8, 10))
        self.call(b.reschedule_booking, str(booking["id"]), at(MON8 + 1, 11), None, OWNER, now=NOW)
        self.assertEqual([d[1].isoformat() for d in self.digests()], ["2027-03-08", "2027-03-09"])

    def test_staff_alerts_setting_validation(self):
        with self.assertRaises(b.InvalidInput):
            self.call(b.update_settings, {"staff_alerts": {"enabled": True}})
        with self.assertRaises(b.InvalidInput):
            self.call(b.update_settings, {"staff_alerts": {"enabled": "yes",
                                                           "new_booking_template_id": None,
                                                           "daily_template_id": None}})
        with self.assertRaises(b.InvalidInput):                   # both templates needed
            self.call(b.update_settings, {"staff_alerts": {
                "enabled": True, "new_booking_template_id": str(uuid.uuid4()),
                "daily_template_id": None}})
        with self.assertRaises(b.InvalidInput):                   # not this tenant's templates
            self.call(b.update_settings, {"staff_alerts": {
                "enabled": True, "new_booking_template_id": str(uuid.uuid4()),
                "daily_template_id": str(uuid.uuid4())}})
        saved = self.call(b.update_settings, {"staff_alerts": {
            "enabled": False, "new_booking_template_id": None, "daily_template_id": None}})
        self.assertFalse(saved["staff_alerts"])


# ======================================================================================== sending
class StaffSenderCase(SenderCase):
    NEW_BODY = ("Hello {{staff_name}}, new booking: {{service_name}} for {{customer_name}} on "
                "{{appointment_date}} at {{appointment_time}}. Ref {{booking_reference}}.")
    DAY_BODY = ("Good morning {{staff_name}}, {{booking_count}} bookings on {{appointment_date}}: "
                "{{schedule}}. See the dashboard.")

    def setUp(self):
        super().setUp()
        # never the customer's number (the customer is "2547000000" + suffix[:2])
        staff_digits = self.suffix[2:4]
        if staff_digits == self.suffix[:2]:
            staff_digits = f"{(int(staff_digits) + 1) % 100:02d}"
        self.staff_wa = "+2547000000" + staff_digits
        self.verify_s2()
        self.new_tpl = self.template(self.NEW_BODY)
        self.day_tpl = self.template(self.DAY_BODY)
        self.config()
        self.addCleanup(self._cleanup_staff)

    def verify_s2(self):
        # Two statements: the trigger clears verification whenever the number changes.
        with superuser() as cur:
            cur.execute("update public.booking_staff set wa_number = %s where id = %s",
                        (self.staff_wa, self.s2))
            cur.execute("update public.booking_staff set wa_verified_number = wa_number, "
                        "wa_verified_at = now(), receives_alerts = true where id = %s", (self.s2,))

    def _cleanup_staff(self):
        with superuser() as cur:
            cur.execute("delete from public.booking_staff_digests where tenant_id = %s", (self.TENANT,))
            cur.execute("delete from public.customer_messaging_consents where customer_id in "
                        "(select id from public.customers where tenant_id = %s and wa_id = %s)",
                        (self.TENANT, self.staff_wa.lstrip("+")))
            cur.execute("delete from public.customers where tenant_id = %s and wa_id = %s",
                        (self.TENANT, self.staff_wa.lstrip("+")))

    def config(self, enabled=True, new=True, day=True):
        self.set_config(enabled=True, send_window={"start": "00:00", "end": "23:59"},
                        staff_alerts={"enabled": enabled,
                                      "new_booking_template_id": self.new_tpl if new else None,
                                      "daily_template_id": self.day_tpl if day else None})

    def alert_row(self, booking_id, *, number=None, minutes_ago=1):
        with superuser() as cur:
            cur.execute("select start_at, customer_id from public.bookings where id = %s",
                        (booking_id,))
            start, customer = cur.fetchone()
            cur.execute(
                "insert into public.booking_reminders (tenant_id, booking_id, kind, recipient_type, "
                "staff_id, customer_id, wa_number_snapshot, anchor_start_at, due_at) values "
                "(%s, %s, 'staff_new_booking', 'staff', %s, %s, %s, %s, now() - make_interval("
                "mins => %s)) returning id",
                (self.TENANT, booking_id, self.s2, customer, number or self.staff_wa, start,
                 minutes_ago))
            return str(cur.fetchone()[0])

    def digest_row(self, day, *, minutes_ago=1):
        with superuser() as cur:
            cur.execute(
                "insert into public.booking_staff_digests (tenant_id, staff_id, schedule_date, "
                "wa_number_snapshot, due_at) values (%s, %s, %s, %s, now() - make_interval("
                "mins => %s)) returning id", (self.TENANT, self.s2, day, self.staff_wa, minutes_ago))
            return str(cur.fetchone()[0])

    def send_staff(self):
        return staff_sender.send_next(self.settings, self.TENANT, send_template=whatsapp.send_template)

    def alert_state(self, row_id, table="booking_reminders"):
        return self.rows(f"select status, reason, provider_message_id from public.{table} "
                         "where id = %s", (row_id,))[0]


class StaffSendingTests(StaffSenderCase):
    def test_a_new_booking_alert_goes_to_the_verified_number_as_the_template(self):
        row = self.alert_row(self.booking())
        result = self.send_staff()
        self.assertEqual((result.outcome, result.row_id), ("sent", row))
        [payload] = self.sent
        self.assertEqual(payload["to"], self.staff_wa.lstrip("+"))
        self.assertEqual(payload["type"], "template")
        values = {p["parameter_name"]: p["text"]
                  for p in payload["template"]["components"][0]["parameters"]}
        self.assertEqual(values["staff_name"], "Tina")
        self.assertEqual(values["customer_name"], "Zawadi")
        self.assertEqual(values["service_name"], "Haircut")
        status, reason, wamid = self.alert_state(row)
        self.assertEqual((status, reason), ("sent", None))
        self.assertTrue(wamid.startswith("wamid.BK"))
        self.assertEqual(self.rows("select event from public.automation_events where subject_id = %s "
                                   "and kind = 'booking_staff_new_booking'", (row,)), [("sent",)])
        self.assertEqual(self.send_staff().outcome, "idle")

    def test_the_daily_schedule_lists_the_day_and_an_empty_day_sends_nothing(self):
        # Two bookings on ONE local day whatever the time the test runs at (self.start is now + 26 h,
        # so "self.start + 2 h" crosses local midnight for evening runs).
        day = self.start.astimezone(NAIROBI).date()
        morning = datetime.combine(day, time(10), NAIROBI).astimezone(UTC)
        noon = datetime.combine(day, time(12), NAIROBI).astimezone(UTC)
        first = self.booking(morning)
        self.booking(noon)
        row = self.digest_row(day)
        self.assertEqual(self.send_staff().outcome, "sent")
        [payload] = self.sent
        values = {p["parameter_name"]: p["text"]
                  for p in payload["template"]["components"][0]["parameters"]}
        self.assertEqual(values["booking_count"], "2")
        self.assertIn("Haircut (Zawadi)", values["schedule"])
        self.assertEqual(self.rows("select status, booking_count from public.booking_staff_digests "
                                   "where id = %s", (row,)), [("sent", 2)])
        with superuser() as cur:
            cur.execute("update public.bookings set status = 'cancelled', cancelled_at = now(), "
                        "cancelled_by_type = 'staff' where id = %s or start_at = %s",
                        (first, noon))
        empty = self.digest_row(day + timedelta(days=1))
        self.assertEqual(self.send_staff().reason, "empty_day")
        self.assertEqual(self.alert_state(empty, "booking_staff_digests")[:2], ("skipped", "empty_day"))
        self.assertEqual(len(self.sent), 1)

    def test_every_reason_a_staff_message_is_not_sent(self):
        cases = []

        def case(name, prepare, expected):
            cases.append((name, prepare, expected))

        def number_changed():
            with superuser() as cur:
                # a number that always differs from the verified one (staff_wa is random)
                changed = "+254700000098" if self.staff_wa == "+254700000099" else "+254700000099"
                cur.execute("update public.booking_staff set wa_number = %s where id = %s",
                            (changed, self.s2))

        def unverified():
            with superuser() as cur:
                cur.execute("update public.booking_staff set receives_alerts = false, "
                            "wa_verified_number = null, wa_verified_at = null where id = %s",
                            (self.s2,))
                cur.execute("update public.booking_staff set receives_alerts = true where id = %s "
                            "and false", (self.s2,))

        def opted_out():
            with superuser() as cur:
                cur.execute("insert into public.customers (tenant_id, wa_id, name) values "
                            "(%s, %s, 'Staff Number') returning id",
                            (self.TENANT, self.staff_wa.lstrip("+")))
                customer = cur.fetchone()[0]
                cur.execute("insert into public.customer_messaging_consents (tenant_id, "
                            "customer_id, category, status, source) values (%s, %s, 'UTILITY', "
                            "'opted_out', 'test')", (self.TENANT, customer))

        def marketing_template():
            with superuser() as cur:
                cur.execute("update public.whatsapp_templates set category = 'MARKETING' "
                            "where id = %s", (self.new_tpl,))

        case("alerts switched off", lambda: self.config(enabled=False), ("stopped", "staff_alerts_off"))
        case("bookings off", lambda: self.set_config(enabled=False), ("stopped", "bookings_off"))
        case("number changed", number_changed, ("stopped", "number_changed"))
        case("alerts off for the specialist", unverified, ("stopped", "alerts_off"))
        case("no template", lambda: self.config(new=False), ("skipped", "template_unavailable"))
        case("marketing template", marketing_template, ("skipped", "template_unavailable"))
        case("opted out", opted_out, ("skipped", "opted_out"))
        case("too late", None, ("skipped", "too_late"))
        for name, prepare, expected in cases:
            with self.subTest(name):
                self.sent.clear()
                self.verify_s2()
                with superuser() as cur:
                    cur.execute("update public.whatsapp_templates set category = 'UTILITY' "
                                "where id = %s", (self.new_tpl,))
                self.config()
                self._cleanup_staff()
                row = self.alert_row(self.booking(self.start + timedelta(days=len(name))),
                                     minutes_ago=200 if prepare is None else 1)
                if prepare:
                    prepare()
                self.send_staff()
                self.assertEqual(self.alert_state(row)[:2], expected)
                self.assertEqual(self.sent, [])

    def test_a_template_changed_after_the_claim_is_not_sent(self):
        row = self.alert_row(self.booking())
        other = self.template(self.NEW_BODY + " Thanks.")

        def switch(*_args, **_kwargs):                # runs between the claim and the send
            self.new_tpl, old = other, self.new_tpl
            self.config()
            self.new_tpl = old
            return "Samma Test"

        with patch.object(staff_sender.automations, "business_name", side_effect=switch):
            self.assertEqual(self.send_staff().reason, "template_unavailable")
        self.assertEqual(self.alert_state(row)[:2], ("skipped", "template_unavailable"))
        self.assertEqual(self.sent, [])

    def test_a_booking_cancelled_or_moved_before_the_send(self):
        booking = self.booking()
        row = self.alert_row(booking)
        with superuser() as cur:
            cur.execute("update public.bookings set start_at = start_at + interval '1 day', "
                        "end_at = end_at + interval '1 day', blocked_until = blocked_until + "
                        "interval '1 day' where id = %s", (booking,))
        self.send_staff()
        self.assertEqual(self.alert_state(row)[:2], ("stopped", "rescheduled"))
        cancelled = self.booking(self.start + timedelta(days=3), status="cancelled")
        row = self.alert_row(cancelled)
        self.send_staff()
        self.assertEqual(self.alert_state(row)[:2], ("stopped", "booking_cancelled"))

    def test_meta_failures_and_stuck_claims_are_never_resent(self):
        rejected = self.alert_row(self.booking())
        self.meta_error = whatsapp.WhatsAppSendError("rejected", 400, provider_code="131026",
                                                     http_status=400)
        self.assertEqual(self.send_staff().outcome, "failed")
        self.assertEqual(self.alert_state(rejected)[:2], ("failed", "not_delivered"))
        ambiguous = self.alert_row(self.booking(self.start + timedelta(days=1)))
        self.meta_error = whatsapp.WhatsAppSendError("timeout", 502, ambiguous=True)
        self.assertEqual(self.send_staff().outcome, "unknown")
        self.assertEqual(self.alert_state(ambiguous)[0], "unknown")
        self.meta_error = None
        stuck = self.alert_row(self.booking(self.start + timedelta(days=2)))
        with superuser() as cur:
            cur.execute("update public.booking_reminders set status = 'sending', attempted_at = "
                        "now() - interval '11 minutes' where id = %s", (stuck,))
        self.assertEqual(self.send_staff().outcome, "idle")
        self.assertEqual(self.alert_state(stuck)[0], "unknown")
        self.assertEqual(self.sent, [])

    def test_the_customer_sender_never_touches_staff_rows_and_the_pump_sends_them(self):
        self.alert_row(self.booking())
        self.assertEqual(self.send().outcome, "idle")             # customer sender
        self.assertEqual(self.sent, [])
        results = staff_sender.send_batch(self.settings, self.TENANT,
                                          send_template=whatsapp.send_template)
        self.assertEqual([r.outcome for r in results], ["sent", "idle"])

    def test_a_number_change_waits_for_an_in_flight_send(self):
        """The send holds the specialist's row: a concurrent number change commits only after
        the row is settled, so a send can never go to a number that is no longer theirs."""
        import threading  # noqa: PLC0415

        row = self.alert_row(self.booking())
        changed = threading.Event()
        order: list[str] = []

        def change_number():
            with superuser() as cur:
                cur.execute("set lock_timeout = '5s'")
                cur.execute("update public.booking_staff set wa_number = '+254700000098' "
                            "where id = %s", (self.s2,))
            order.append("number_changed")
            changed.set()

        def during_meta():
            thread = threading.Thread(target=change_number)
            thread.start()
            self.assertFalse(changed.wait(0.5))                   # blocked by the send
            order.append("sent")
            self.before_meta = None
            self._thread = thread

        self.before_meta = during_meta
        self.assertEqual(self.send_staff().outcome, "sent")
        self._thread.join(10)
        self.assertEqual(order, ["sent", "number_changed"])
        self.assertEqual(self.alert_state(row)[0], "sent")


# ======================================================================================== webhook
class VerifyWebhookTests(unittest.TestCase):
    setUp = consent_tests.ConsentWebhookTests.setUp
    _make_app = consent_tests.ConsentWebhookTests._make_app
    _fake_dispatch = consent_tests.ConsentWebhookTests._fake_dispatch
    _state = consent_tests.ConsentWebhookTests._state
    _post_payload = consent_tests.ConsentWebhookTests._post_payload

    def test_a_verify_message_is_answered_without_a_customer_turn(self):
        with patch("platform_admin.routes.bookings_admin_service.handle_verify_message",
                   return_value=("verified", {"id": "s-1", "display_name": "Tina Test"})) as handle:
            response = self._post_payload(consent_tests._text_payload("VERIFY 123456"))
        self.assertEqual(response.json["staff_verify"], "verified")
        self.assertEqual(handle.call_args.args[2:], ("+15550001", "123456"))
        self.stubs["customer"].assert_not_called()
        self.stubs["save_message"].assert_not_called()
        self.stubs["engine"].assert_not_called()
        self.assertIn("Thank you, Tina", self.stubs["send"].call_args.kwargs["text"])
        self.assertEqual(self.stubs["update_event"].call_args.args[3], "processed")

    def test_wrong_code_and_a_number_with_no_pending_code(self):
        with patch("platform_admin.routes.bookings_admin_service.handle_verify_message",
                   return_value=("wrong_code", {"id": "s-1", "display_name": "Tina"})):
            response = self._post_payload(consent_tests._text_payload("verify 000000"))
        self.assertEqual(response.json["staff_verify"], "wrong_code")
        self.assertIn("not right", self.stubs["send"].call_args.kwargs["text"])
        with patch("platform_admin.routes.bookings_admin_service.handle_verify_message",
                   return_value=("none", None)):
            self._post_payload(consent_tests._text_payload("VERIFY 123456", "wamid.in-2"))
        self.stubs["customer"].assert_called()                   # an ordinary customer message

    def test_a_database_failure_fails_closed(self):
        with patch("platform_admin.routes.bookings_admin_service.handle_verify_message",
                   side_effect=RuntimeError("db down")):
            response = self._post_payload(consent_tests._text_payload("VERIFY 123456"))
        self.assertEqual(response.json["staff_verify"], "error")
        self.stubs["engine"].assert_not_called()
        self.stubs["send"].assert_not_called()
        self.assertEqual(self.stubs["update_event"].call_args.args[3:5],
                         ("failed", "staff_verify_failed"))


# ====================================================================================== dashboard
class DashboardTests(DashboardCase):
    def test_owner_gets_a_code_and_switches_alerts_on_once_verified(self):
        staff_id = self.new_staff("Neema Test", wa_number="+254700000081")
        response = self.post(f"/team/{staff_id}/verify")
        self.assertEqual(response.status_code, 302)
        page = self.html(self.get(f"/team/{staff_id}"))
        code = re.search(r"VERIFY (\d{6})", page)
        self.assertIsNotNone(code)
        self.assertIn("Code sent", page)
        self.assertEqual(self.post(f"/team/{staff_id}/alerts", receives_alerts="1",
                                   alert_scope="all_bookings").status_code, 400)
        outcome, _ = bookings_service.handle_verify_message(self.settings, T1, "+254700000081",
                                                            code.group(1))
        self.assertEqual(outcome, "verified")
        page = self.html(self.get(f"/team/{staff_id}"))
        self.assertIn("receives_alerts", page)
        self.assertEqual(self.post(f"/team/{staff_id}/alerts", receives_alerts="1",
                                   alert_scope="all_bookings").status_code, 302)
        self.assertEqual(self.rows("select receives_alerts, alert_scope from public.booking_staff "
                                   "where id = %s", (staff_id,)), [(True, "all_bookings")])
        actions = [r[0] for r in self.rows("select action from public.audit_log where entity_id = %s "
                                           "order by id", (staff_id,))]
        self.assertIn("bookings.staff_verify_requested", actions)
        self.assertIn("bookings.staff_verify_verified", actions)
        self.assertIn("bookings.staff_alerts_saved", actions)
        for send in self.send_mocks:
            send.assert_not_called()

    def test_staff_members_cannot_request_codes_or_switch_alerts(self):
        staff_id = self.new_staff("Baraka Test", wa_number="+254700000082")
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.post(f"/team/{staff_id}/verify").status_code, 403)
        self.assertEqual(self.post(f"/team/{staff_id}/alerts", receives_alerts="1",
                                   alert_scope="assigned_only").status_code, 403)

    def test_settings_page_saves_staff_alerts_with_utility_templates_only(self):
        page = self.html(self.get("/settings"))
        self.assertIn("Staff alerts", page)
        form = {"slot_granularity_minutes": "15", "min_notice_minutes": "60",
                "max_advance_days": "60", "cancellation_cutoff_hours": "2", "approval": "auto",
                "send_window_start": "07:00", "send_window_end": "21:00", "staff_alerts_form": "1",
                "staff_alerts_enabled": "1", "staff_new_booking_template": "",
                "staff_daily_template": ""}
        self.assertEqual(self.post("/settings", **form).status_code, 400)       # templates needed
        form.update(staff_new_booking_template=str(uuid.uuid4()),
                    staff_daily_template=str(uuid.uuid4()))
        self.assertEqual(self.post("/settings", **form).status_code, 400)       # not theirs
        form.update(staff_alerts_enabled="", staff_new_booking_template="",
                    staff_daily_template="")
        self.assertEqual(self.post("/settings", **form).status_code, 302)
        configuration = self.rows("select configuration from public.tenant_settings "
                                  "where tenant_id = %s", (T1,))[0][0]
        self.assertEqual(configuration["bookings"]["staff_alerts"],
                         {"enabled": False, "new_booking_template_id": None,
                          "daily_template_id": None})


if __name__ == "__main__":
    unittest.main()
