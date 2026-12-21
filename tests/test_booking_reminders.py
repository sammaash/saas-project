"""Bookings Phase 3a (migration 0060): customer booking messages.

* unit: the canonical kind map against the migration, the send-window rules (incl. DST), texts and
  the "Remind me" button;
* scheduling (real core functions, RLS and triggers on tenant one): which rows a create, confirm,
  reschedule and cancel write, idempotency, the automation switches;
* sending (real sender, dispatch boundary and send gate; only the HTTPS call to Meta is faked):
  free-form vs template, consent (D-3), staff-handled chats (D-6), phone-only contacts, every stop
  reason, exactly-once under concurrency, unknown outcomes never resent, stuck claims;
* the "Remind me" tap (service and webhook), the dashboard pages, staff-recorded consent.

Everything is fictional (names, +2547000000xx-style numbers); nothing leaves the machine.
"""

from __future__ import annotations

import json
import random
import re
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from platform_admin.config import Settings
from platform_admin.services import automation_pump
from platform_admin.services import automations as am
from platform_admin.services import booking_reminders as sender
from platform_admin.services import message_templates as mt
from platform_admin.services import outbound_dispatch
from platform_admin.services import whatsapp
from platform_admin.services.validation import ServiceError
from saas import booking_reminders as core
from saas import bookings as b
from saas.tenant_context import tenant_transaction
import tests.test_messaging_consent as consent_tests
from tests.saas_test_support import TENANT_ONE_CHANNEL_ID, app_backend_test_url
from tests.test_bookings_dashboard import T1, DashboardCase
from tests.test_bookings_db import MON8, NOW, OWNER, BookingsDbCase, at, superuser

UTC = timezone.utc
NAIROBI = ZoneInfo("Africa/Nairobi")
REPO = Path(__file__).resolve().parent.parent
# The latest migration that rewrote the kind CHECKs (0063 added follow-up and rebook).
MIGRATION = (REPO / "db" / "migrations" / "0063_booking_followup_rebook.sql").read_text(encoding="utf-8")
CUSTOMER_ACTOR = b.Actor("customer", None)


def _check_list(name: str) -> list[str]:
    match = re.search(name + r"\s+check \(kind in \(([^)]*)\)\)", MIGRATION)
    assert match, name
    return re.findall(r"'([a-z0-9_]+)'", match.group(1))


def local(day: int, hour: int, minute: int = 0, month: int = 3) -> datetime:
    return datetime(2027, month, day, hour, minute, tzinfo=NAIROBI).astimezone(UTC)


# =========================================================================================== unit
class KindMapTests(unittest.TestCase):
    def test_the_kind_map_is_the_single_source_of_truth_for_the_migration(self):
        # 0063 also lists the staff kind (0061) in the work-kind CHECK and the two staff event
        # kinds in the events CHECK; compare as sets (order is not part of the contract).
        self.assertEqual(sorted(_check_list("booking_reminders_kind_check")),
                         sorted(core.ALL_WORK_KINDS))
        base = ["quotation_followup", "restock"]
        self.assertEqual(_check_list("messaging_automations_kind_check"),
                         base + list(core.AUTOMATION_KINDS))
        self.assertEqual(sorted(_check_list("automation_events_kind_check")),
                         sorted(base + list(core.AUTOMATION_KINDS) + ["booking_staff_new_booking",
                                                                      "booking_staff_daily"]))
        for kind in ("followup", "rebook"):
            self.assertIn(kind, core.WORK_KINDS)
            self.assertIn(kind, core.POST_VISIT_KINDS)
        self.assertEqual(am.BOOKING_KINDS, core.AUTOMATION_KINDS)
        for kind in am.BOOKING_KINDS:
            self.assertIn(kind, am.KIND_LABELS)
            self.assertIn(kind, am.USE_LABELS)
            self.assertIn("appointment_date", am.VARIABLES[kind])
        # The staff daily digest is never a booking_reminders kind (design D-11).
        self.assertNotIn("staff_daily", core.WORK_KINDS)

    def test_every_reason_the_sender_can_record_has_an_owner_label(self):
        reasons = set(sender.STOP_REASONS) | {
            "automation_off", "not_confirmed", "too_late", "outside_send_window",
            "phone_only_contact", "opted_out", "no_consent", "no_conversation",
            "template_unavailable", "prepare_failed", "not_delivered"}
        missing = sorted(r for r in reasons if r not in am.REASON_LABELS)
        self.assertEqual(missing, [])
        self.assertEqual(am.REASON_LABELS["superseded"], "The customer asked for a newer quotation")
        self.assertEqual(am.REASON_LABELS["expired"], "Nothing was sent within 90 days")


class SendWindowTests(unittest.TestCase):
    W = core.DEFAULT_WINDOW
    NOW = local(1, 6)

    def due(self, kind, start, window=None, now=None, tz=NAIROBI):
        return core.reminder_due(kind, start, tz, window or self.W, now or self.NOW)

    def test_parse_window(self):
        self.assertEqual(core.parse_window({}), (420, 1260))
        self.assertEqual(core.parse_window({"bookings": {"send_window": {"start": "08:30",
                                                                           "end": "20:00"}}}),
                         (510, 1200))
        for bad in ({"start": "9:00", "end": "20:00"}, {"start": "20:00", "end": "20:30"},
                    {"start": "25:00", "end": "26:00"}, "07:00-21:00", None):
            with self.subTest(bad=bad):
                self.assertEqual(core.parse_window({"bookings": {"send_window": bad}}),
                                 core.DEFAULT_WINDOW)

    def test_an_in_window_reminder_is_exact(self):
        start = local(10, 14)
        self.assertEqual(self.due("reminder_24h", start), (start - timedelta(hours=24), None))
        self.assertEqual(self.due("reminder_2h", start), (start - timedelta(hours=2), None))

    def test_the_24h_reminder_only_ever_moves_earlier(self):
        # 23:30 appointment -> 23:30 the day before is after 21:00 -> 21:00 that evening
        self.assertEqual(self.due("reminder_24h", local(10, 23, 30)), (local(9, 21), None))
        # 06:30 appointment -> 06:30 the day before is before 07:00 -> 21:00 two evenings before
        self.assertEqual(self.due("reminder_24h", local(10, 6, 30)), (local(8, 21), None))

    def test_the_2h_reminder_moves_to_the_window_start_only_with_30_minutes_to_spare(self):
        self.assertEqual(self.due("reminder_2h", local(10, 8)), (local(10, 7), None))
        self.assertEqual(self.due("reminder_2h", local(10, 7, 30)), (local(10, 7), None))
        self.assertEqual(self.due("reminder_2h", local(10, 7, 20)), (None, "outside_send_window"))
        self.assertEqual(self.due("reminder_2h", local(10, 23, 30)), (local(10, 21), None))

    def test_a_reminder_already_due_is_not_created(self):
        start = self.NOW + timedelta(hours=3)          # booked 3 hours ahead
        self.assertEqual(self.due("reminder_24h", start), (None, "too_late"))
        self.assertIsNotNone(self.due("reminder_2h", start)[0])

    def test_custom_window(self):
        window = (9 * 60, 17 * 60)
        self.assertEqual(self.due("reminder_24h", local(10, 8), window), (local(8, 17), None))

    def test_dst_change_keeps_the_reminder_exactly_24_hours_before_the_instant(self):
        london = ZoneInfo("Europe/London")
        start = datetime(2027, 3, 28, 10, 0, tzinfo=london).astimezone(UTC)   # first BST day
        due, reason = self.due("reminder_24h", start, now=datetime(2027, 3, 1, tzinfo=UTC), tz=london)
        self.assertIsNone(reason)
        self.assertEqual(start - due, timedelta(hours=24))
        self.assertEqual(due.astimezone(london).hour, 9)        # 09:00 GMT the day before
        self.assertTrue(core.in_window(due, london, self.W))


class TextTests(unittest.TestCase):
    VALUES = {"customer_name": "Amina", "service_name": "Haircut", "staff_name": "Tina",
              "appointment_date": "Mon 8 Mar", "appointment_time": "10:00 AM",
              "booking_reference": "BK-ABCDEF", "business_name": "Amani", "cancellation_cutoff": "2 hours"}

    def test_texts(self):
        confirmation = sender.message_text("confirmation", self.VALUES, ask_reminder=True)
        self.assertIn("confirmed: Haircut with Tina on Mon 8 Mar at 10:00 AM", confirmation)
        self.assertIn("BK-ABCDEF", confirmation)
        self.assertIn("Remind me", confirmation)
        self.assertNotIn("Remind me", sender.message_text("confirmation", self.VALUES))
        self.assertIn("reminder of your Haircut", sender.message_text("reminder_24h", self.VALUES))
        self.assertIn("has been cancelled", sender.message_text("cancellation", self.VALUES))
        self.assertIn("has moved to Mon 8 Mar at 10:00 AM", sender.message_text("reschedule", self.VALUES))

    def test_button_round_trip_and_meta_limits(self):
        booking = str(uuid.uuid4())
        [button] = sender.remind_button(booking)
        self.assertEqual(sender.parse_button(button["id"]), booking)
        self.assertLessEqual(len(button["title"]), 20)
        for bad in ("booking.v1.remind.x", "booking.v2.remind." + booking, "restock.v1.yes." + booking,
                    None, "booking.v1.remind." + booking + "x"):
            self.assertIsNone(sender.parse_button(bad))

    def test_formats(self):
        self.assertEqual(sender.format_time(local(8, 14, 5), NAIROBI), "2:05 PM")
        self.assertEqual(sender.format_time(local(8, 0, 30), NAIROBI), "12:30 AM")
        self.assertEqual(sender.format_date(local(8, 14), NAIROBI), "Mon 8 Mar")


# ===================================================================================== scheduling
class ReminderDbCase(BookingsDbCase):
    def enable(self, *kinds, tenant=None, template_id=None):
        with superuser() as cur:
            for kind in kinds:
                cur.execute(
                    "insert into public.messaging_automations (tenant_id, kind, enabled, template_id) "
                    "values (%s, %s, true, %s) on conflict (tenant_id, kind) do update set "
                    "enabled = true, template_id = coalesce(excluded.template_id, "
                    "messaging_automations.template_id)",
                    (tenant or self.TENANT, core.automation_kind(kind), template_id))

    def reminder_rows(self, booking_id=None):
        sql = ("select kind, status, reason, due_at, anchor_start_at from public.booking_reminders "
               "where tenant_id = %s" + (" and booking_id = %s" if booking_id else "") +
               " order by kind, anchor_start_at")
        return [dict(zip(("kind", "status", "reason", "due_at", "anchor"), r))
                for r in self.rows(sql, (self.TENANT, booking_id) if booking_id else (self.TENANT,))]


class SchedulingTests(ReminderDbCase):
    ALL = core.WORK_KINDS

    def test_nothing_is_scheduled_while_every_booking_message_is_off(self):
        booking = self.book(at(MON8, 10))
        self.assertEqual(self.reminder_rows(), [])
        self.call(b.reschedule_booking, str(booking["id"]), at(MON8, 11), None, OWNER, now=NOW)
        self.call(b.cancel_booking, str(booking["id"]), OWNER, now=NOW)
        self.assertEqual(self.reminder_rows(), [])

    def test_a_confirmed_booking_schedules_its_confirmation_and_both_reminders(self):
        self.enable(*self.ALL)
        booking = self.book(at(MON8, 10))
        rows = {r["kind"]: r for r in self.reminder_rows()}
        self.assertEqual(set(rows), {"confirmation", "reminder_24h", "reminder_2h"})
        self.assertTrue(all(r["status"] == "scheduled" for r in rows.values()))
        self.assertEqual(rows["reminder_24h"]["due_at"], at(MON8 - 1, 10))
        self.assertEqual(rows["reminder_2h"]["due_at"], at(MON8, 8))
        self.assertLess(rows["confirmation"]["due_at"], datetime.now(UTC) + timedelta(minutes=1))
        self.assertTrue(all(r["anchor"] == at(MON8, 10) for r in rows.values()))
        events = [r[0] for r in self.rows("select event from public.booking_events "
                                          "where booking_id = %s order by id", (str(booking["id"]),))]
        self.assertEqual(events.count("reminder_scheduled"), 3)
        kinds = [r[0] for r in self.rows("select kind from public.automation_events where tenant_id = %s "
                                         "and event = 'scheduled'", (self.TENANT,))]
        self.assertEqual(sorted(kinds), sorted(["booking_confirmation", "booking_reminder_24h",
                                                "booking_reminder_2h"]))

    def test_only_the_switched_on_kinds_are_scheduled(self):
        self.enable("reminder_2h")
        self.book(at(MON8, 10))
        self.assertEqual([r["kind"] for r in self.reminder_rows()], ["reminder_2h"])

    def test_a_replayed_create_or_confirm_schedules_nothing_new(self):
        self.enable(*self.ALL)
        booking = self.book(at(MON8, 10), key="replay-key-0001")
        again = self.book(at(MON8, 10), key="replay-key-0001")
        self.assertTrue(again["replayed"])
        with tenant_transaction(self.TENANT, app_backend_test_url()) as cur:
            core.on_confirmed(cur, booking, NAIROBI, core.DEFAULT_WINDOW, NOW)
        self.assertEqual(len(self.reminder_rows()), 3)

    def test_a_pending_booking_gets_its_messages_when_it_is_confirmed(self):
        self.enable(*self.ALL)
        self.set_config(enabled=True, auto_confirm=False)
        booking = self.book(at(MON8, 10))
        self.assertEqual(booking["status"], "pending")
        self.assertEqual(self.reminder_rows(), [])
        self.call(b.set_status, str(booking["id"]), "confirmed", OWNER, now=NOW)
        self.assertEqual({r["kind"] for r in self.reminder_rows()},
                         {"confirmation", "reminder_24h", "reminder_2h"})

    def test_a_reschedule_stops_the_old_rows_and_schedules_a_notice_and_fresh_reminders(self):
        self.enable(*self.ALL)
        booking = self.book(at(MON8, 10))
        self.call(b.reschedule_booking, str(booking["id"]), at(MON8 + 1, 14), None, OWNER, now=NOW)
        rows = self.reminder_rows()
        old = [r for r in rows if r["anchor"] == at(MON8, 10)]
        new = [r for r in rows if r["anchor"] == at(MON8 + 1, 14)]
        self.assertEqual({(r["kind"], r["status"], r["reason"]) for r in old},
                         {("confirmation", "stopped", "rescheduled"),
                          ("reminder_24h", "stopped", "rescheduled"),
                          ("reminder_2h", "stopped", "rescheduled")})
        self.assertEqual({(r["kind"], r["status"]) for r in new},
                         {("reschedule", "scheduled"), ("reminder_24h", "scheduled"),
                          ("reminder_2h", "scheduled")})
        # never two live reminders for one start
        live = [(r["kind"], r["anchor"]) for r in rows if r["status"] == "scheduled"]
        self.assertEqual(len(live), len(set(live)))

    def test_moving_back_to_an_earlier_start_schedules_its_messages_again(self):
        self.enable(*self.ALL)
        booking = self.book(at(MON8, 10))
        bid = str(booking["id"])
        for target in (at(MON8 + 1, 14), at(MON8, 10), at(MON8 + 1, 14)):
            self.call(b.reschedule_booking, bid, target, None, OWNER, now=NOW)
            live = {(r["kind"], r["anchor"]) for r in self.reminder_rows(bid) if r["status"] == "scheduled"}
            self.assertEqual(live, {("reschedule", target), ("reminder_24h", target),
                                    ("reminder_2h", target)}, target)
        # a reminder already SENT for a start is never scheduled again for that start
        with superuser() as cur:
            cur.execute("update public.booking_reminders set status = 'sent', settled_at = now() "
                        "where booking_id = %s and status = 'scheduled'", (bid,))
        self.call(b.reschedule_booking, bid, at(MON8, 10), None, OWNER, now=NOW)
        self.call(b.reschedule_booking, bid, at(MON8 + 1, 14), None, OWNER, now=NOW)
        live = {r["kind"] for r in self.reminder_rows(bid) if r["status"] == "scheduled"}
        self.assertEqual(live, {"reschedule"})

    def test_cancelling_stops_everything_and_tells_the_customer_unless_they_cancelled(self):
        self.enable(*self.ALL)
        staff_cancelled = self.book(at(MON8, 10))
        self.call(b.cancel_booking, str(staff_cancelled["id"]), OWNER, now=NOW)
        rows = self.reminder_rows(str(staff_cancelled["id"]))
        self.assertEqual({(r["kind"], r["status"], r["reason"]) for r in rows},
                         {("confirmation", "stopped", "booking_cancelled"),
                          ("reminder_24h", "stopped", "booking_cancelled"),
                          ("reminder_2h", "stopped", "booking_cancelled"),
                          ("cancellation", "scheduled", None)})
        own = self.book(at(MON8, 12), customer=self.customer2)
        self.call(b.cancel_booking, str(own["id"]), CUSTOMER_ACTOR, now=NOW)
        self.assertNotIn("cancellation", {r["kind"] for r in self.reminder_rows(str(own["id"]))})

    def test_completing_a_booking_stops_what_is_left(self):
        self.enable("reminder_2h")
        booking = self.book(at(MON8, 10))
        self.call(b.set_status, str(booking["id"]), "completed", OWNER, now=at(MON8, 11))
        self.assertEqual([(r["status"], r["reason"]) for r in self.reminder_rows()],
                         [("stopped", "booking_closed")])

    def test_a_reminder_that_would_already_be_due_is_logged_not_created(self):
        self.enable("reminder_24h", "reminder_2h")
        booking = self.book(at(MON8, 10))
        with superuser() as cur:
            cur.execute("delete from public.booking_reminders where tenant_id = %s", (self.TENANT,))
        with tenant_transaction(self.TENANT, app_backend_test_url()) as cur:
            core.on_confirmed(cur, booking, NAIROBI, core.DEFAULT_WINDOW, at(MON8, 7))
        self.assertEqual([r["kind"] for r in self.reminder_rows()], ["reminder_2h"])
        self.assertIn(("booking_reminder_24h", "not_scheduled", "too_late"), self.rows(
            "select kind, event, reason from public.automation_events where tenant_id = %s",
            (self.TENANT,)))

    def test_a_scheduling_failure_never_fails_the_booking(self):
        self.enable(*self.ALL)
        with patch.object(core, "_enabled_kinds", side_effect=RuntimeError("boom")), \
                self.assertLogs("saas.booking_reminders", "ERROR"):
            booking = self.book(at(MON8, 10))
        self.assertEqual(booking["status"], "confirmed")
        self.assertEqual(self.reminder_rows(), [])

    def test_the_send_window_setting_is_validated_and_read_back(self):
        self.call(b.update_settings, {"send_window": {"start": "08:00", "end": "20:00"}})
        self.assertEqual(self.call(lambda t, url: b.parse_settings(
            self.rows("select configuration from public.tenant_settings where tenant_id = %s",
                      (t,))[0][0], "Africa/Nairobi")).send_window, (480, 1200))
        for bad in ({"start": "08:00", "end": "08:30"}, {"start": "8", "end": "20:00"},
                    {"start": "08:00"}, "08:00"):
            with self.subTest(bad=bad), self.assertRaises(b.InvalidInput):
                self.call(b.update_settings, {"send_window": bad})


# ======================================================================================== sending
class SenderCase(ReminderDbCase):
    """Tenant one with a WhatsApp customer, a conversation on the seed channel and Meta faked."""

    def setUp(self):
        super().setUp()
        self.settings = Settings(
            secret_key="k" * 40, cookie_secure=False, app_database_url=app_backend_test_url(),
            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never",
            whatsapp_send_enabled=True, messaging_automations_enabled=True)
        suffix = str(uuid.uuid4().int)[:6]
        self.suffix = suffix
        self.wa_id = "2547000000" + suffix[:2]
        with superuser() as cur:
            cur.execute("delete from public.customers where tenant_id = %s and wa_id = %s",
                        (self.TENANT, self.wa_id))
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, "
                        "'Zawadi Test') returning id", (self.TENANT, self.wa_id))
            self.cust = str(cur.fetchone()[0])
            cur.execute("update public.tenant_channels set status = 'active' where id = %s",
                        (TENANT_ONE_CHANNEL_ID,))
            cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id) "
                        "values (%s, %s, %s) returning id", (self.TENANT, self.cust,
                                                              TENANT_ONE_CHANNEL_ID))
            self.conv = str(cur.fetchone()[0])
        self.created_customers.append(self.cust)
        self.addCleanup(self._cleanup_sender)
        self.sent: list[dict] = []
        self.meta_error: Exception | None = None
        self.before_meta = None
        for target, attr, kwargs in ((whatsapp, "_open_json", {"side_effect": self._fake_meta}),
                                     (whatsapp, "access_token", {"return_value": "test-token"})):
            patcher = patch.object(target, attr, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.start = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=26)
        # A whole-day sending window, so these tests never depend on the time they run at
        # (the window itself is tested in SendWindowTests and the dedicated test below).
        self.set_config(enabled=True, send_window={"start": "00:00", "end": "23:59"})

    def _cleanup_sender(self):
        with superuser() as cur:
            cur.execute("delete from public.booking_reminders where tenant_id = %s", (self.TENANT,))
            cur.execute("delete from public.customer_messaging_consents where customer_id = %s",
                        (self.cust,))
            cur.execute("delete from public.conversation_control_events where conversation_id = %s",
                        (self.conv,))
            cur.execute("delete from public.messages where conversation_id = %s", (self.conv,))
            cur.execute("delete from public.booking_events where booking_id in (select id from "
                        "public.bookings where customer_id = any(%s::uuid[]))",
                        ([self.cust, self.customer],))
            cur.execute("delete from public.bookings where customer_id = any(%s::uuid[])",
                        ([self.cust, self.customer],))
            cur.execute("delete from public.conversations where id = %s", (self.conv,))
            cur.execute("delete from public.whatsapp_template_events where template_id in (select id "
                        "from public.whatsapp_templates where name like 'bk_test_%%')")
            cur.execute("delete from public.messaging_automations where tenant_id = %s "
                        "and kind like 'booking%%'", (self.TENANT,))
            cur.execute("delete from public.whatsapp_templates where name like 'bk_test_%%'")

    def _fake_meta(self, request):
        if self.before_meta is not None:
            self.before_meta()
        if self.meta_error is not None:
            raise self.meta_error
        self.sent.append(json.loads(request.data))
        return {"messages": [{"id": f"wamid.BK{self.suffix}{len(self.sent)}"}]}

    # -- fixtures --------------------------------------------------------------------------
    def booking(self, start=None, status="confirmed", conversation=True):
        start = start or self.start
        cancelled = status == "cancelled"
        with superuser() as cur:
            cur.execute(
                "insert into public.bookings (tenant_id, reference, customer_id, conversation_id, "
                "service_id, staff_id, start_at, end_at, buffer_after_minutes, blocked_until, status, "
                "source, service_name, duration_minutes, idempotency_key, cancelled_at, "
                "cancelled_by_type) values (%s, %s, %s, %s, %s, "
                "%s, %s, %s, 0, %s, %s, 'dashboard', 'Haircut', 60, %s, "
                + ("now(), 'staff'" if cancelled else "null, null") + ") returning id",
                (self.TENANT, "BK-" + "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(6)), self.cust,
                 self.conv if conversation else None, self.sid, self.s2, start,
                 start + timedelta(hours=1), start + timedelta(hours=1), status, f"k-{uuid.uuid4()}"))
            return str(cur.fetchone()[0])

    def row(self, booking_id, kind, *, due_minutes_ago=1, anchor=None):
        with superuser() as cur:
            cur.execute("select start_at from public.bookings where id = %s", (booking_id,))
            start = cur.fetchone()[0]
            cur.execute(
                "insert into public.booking_reminders (tenant_id, booking_id, kind, customer_id, "
                "anchor_start_at, due_at) values (%s, %s, %s, %s, %s, now() - make_interval(mins => %s)) "
                "returning id", (self.TENANT, booking_id, kind, self.cust, anchor or start,
                                 due_minutes_ago))
            return str(cur.fetchone()[0])

    def inbound(self, minutes_ago=5):
        with superuser() as cur:
            cur.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, created_at, received_at) "
                "values (%s, %s, %s, 'inbound', 'customer', %s, 'text', 'hi', "
                "now() - make_interval(mins => %s), now() - make_interval(mins => %s))",
                (self.TENANT, TENANT_ONE_CHANNEL_ID, self.conv, f"wamid.in{uuid.uuid4().hex[:10]}",
                 minutes_ago, minutes_ago))

    def consent(self, status="opted_in", category="UTILITY"):
        with superuser() as cur:
            cur.execute("insert into public.customer_messaging_consents (tenant_id, customer_id, "
                        "category, status, source) values (%s, %s, %s, %s, 'test')",
                        (self.TENANT, self.cust, category, status))

    def template(self, body="Hello {{customer_name}}, see you on {{appointment_date}} at "
                            "{{appointment_time}}. Reply here to change it."):
        names = mt.placeholders(body)
        variables = [{"name": n, "example": "x"} for n in names]
        draft = {"name": f"bk_test_{uuid.uuid4().hex[:8]}", "language": "en", "category": "UTILITY",
                 "header_text": None, "body_text": body, "footer_text": None,
                 "variables": variables, "channel_id": TENANT_ONE_CHANNEL_ID}
        digest = mt.content_hash(draft)
        with superuser() as cur:
            cur.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, "
                "category, header_text, body_text, variables, status, meta_template_id, meta_status, "
                "content_hash, approved_hash, approved_by, approved_at) values (%s, %s, %s, 'en', "
                "'UTILITY', null, %s, %s::jsonb, 'approved', %s, 'APPROVED', %s, %s, %s, now()) "
                "returning id", (self.TENANT, TENANT_ONE_CHANNEL_ID, draft["name"], body,
                                 json.dumps(variables), str(uuid.uuid4().int)[:15], digest, digest,
                                 OWNER.user_id))
            return str(cur.fetchone()[0])

    def send(self, dispatch=None):
        return sender.send_next(self.settings, self.TENANT, send_text=whatsapp.send_text,
                                send_template=whatsapp.send_template,
                                send_buttons=whatsapp.send_buttons,
                                dispatch=dispatch or outbound_dispatch.dispatch_reply)

    def state(self, reminder_id):
        return self.rows("select status, reason, message_id is not null, wa_number_snapshot "
                         "from public.booking_reminders where id = %s", (reminder_id,))[0]


class SendingTests(SenderCase):
    def test_a_confirmation_inside_the_window_offers_the_remind_me_button(self):
        self.enable("confirmation", "reminder_24h")
        self.inbound()
        booking = self.booking()
        rid = self.row(booking, "confirmation")
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("sent", None))
        [payload] = self.sent
        self.assertEqual(payload["type"], "interactive")
        self.assertEqual(payload["to"], self.wa_id)
        self.assertIn("your booking is confirmed: Haircut with Tina", payload["interactive"]["body"]["text"])
        [button] = payload["interactive"]["action"]["buttons"]
        self.assertEqual(button["reply"]["id"], f"booking.v1.remind.{booking}")
        self.assertEqual(self.state(rid)[:3], ("sent", None, True))
        self.assertEqual(self.state(rid)[3], self.wa_id)
        self.assertIn(("reminder_sent",), self.rows(
            "select event from public.booking_events where booking_id = %s", (booking,)))
        self.assertEqual(self.send().outcome, "idle")                    # exactly once

    def test_no_button_when_reminders_are_off_or_the_customer_already_opted_in(self):
        self.enable("confirmation")
        self.inbound()
        self.row(self.booking(), "confirmation")
        self.send()
        self.assertEqual(self.sent[-1]["type"], "text")
        self.enable("reminder_2h")
        self.consent()
        self.row(self.booking(self.start + timedelta(days=1)), "confirmation")
        self.send()
        self.assertEqual(self.sent[-1]["type"], "text")

    def test_reminders_need_the_customers_utility_opt_in(self):
        self.enable("reminder_24h")
        self.inbound()
        rid = self.row(self.booking(), "reminder_24h")
        self.assertEqual((self.send().reason, self.state(rid)[:2]), ("no_consent", ("skipped", "no_consent")))
        self.assertEqual(self.sent, [])

    def test_outside_the_window_the_assigned_template_is_used(self):
        template_id = self.template()
        self.enable("reminder_24h", template_id=template_id)
        self.consent()
        rid = self.row(self.booking(), "reminder_24h")
        self.assertEqual(self.send().outcome, "sent")
        [payload] = self.sent
        self.assertEqual(payload["type"], "template")
        params = payload["template"]["components"][0]["parameters"]
        self.assertEqual([p.get("parameter_name") for p in params],
                         ["customer_name", "appointment_date", "appointment_time"])
        self.assertEqual(params[0]["text"], "Zawadi")
        self.assertEqual(self.rows("select template_id::text from public.booking_reminders where id = %s",
                                   (rid,))[0][0], template_id)

    def test_without_a_usable_template_it_is_skipped_and_the_owner_is_told(self):
        self.enable("reminder_24h")
        self.consent()
        rid = self.row(self.booking(), "reminder_24h")
        self.assertEqual(self.send().reason, "template_unavailable")
        self.assertEqual(self.state(rid)[:2], ("skipped", "template_unavailable"))
        attention = self.rows("select attention from public.messaging_automations where tenant_id = %s "
                              "and kind = 'booking_reminder_24h'", (self.TENANT,))[0][0]
        self.assertIn("24-hour reminder was not sent", attention)

    def test_a_template_needs_consent_even_for_a_confirmation(self):
        self.enable("confirmation", template_id=self.template())
        rid = self.row(self.booking(), "confirmation")
        self.assertEqual(self.send().reason, "no_consent")
        self.assertEqual(self.state(rid)[0], "skipped")
        self.assertEqual(self.sent, [])

    def test_messages_still_go_out_while_staff_handle_the_chat(self):     # D-6
        self.enable("confirmation")
        self.inbound()
        with superuser() as cur:
            cur.execute("update public.conversations set ai_mode = 'human' where id = %s",
                        (self.conv,))
        rid = self.row(self.booking(), "confirmation")
        self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(self.state(rid)[0], "sent")

    def test_stop_and_skip_reasons(self):
        self.enable(*core.WORK_KINDS)
        self.inbound()
        self.consent()
        cases = []

        def case(name, *, kind="reminder_2h", status="confirmed", start=None, anchor=None, before=None,
                 expected):
            start = start or self.start + timedelta(days=len(cases))   # no overlapping bookings
            booking = self.booking(start=start, status=status)
            rid = self.row(booking, kind, anchor=anchor)
            if before:
                before(booking)
            cases.append((name, rid, expected))
            result = self.send()
            self.assertEqual(result.reason, expected[1], name)

        case("cancelled", status="cancelled", expected=("stopped", "booking_cancelled"))
        case("closed", status="completed", expected=("stopped", "booking_closed"))
        case("pending", status="pending", expected=("skipped", "not_confirmed"))
        case("moved", anchor=self.start + timedelta(days=3, hours=-5), expected=("stopped", "rescheduled"))
        case("not cancelled", kind="cancellation", expected=("stopped", "not_cancelled"))
        case("too late", kind="confirmation", before=lambda bk: self.rows(
            "update public.booking_reminders set due_at = now() - interval '2 hours' "
            "where booking_id = %s returning 1", (bk,)), expected=("skipped", "too_late"))
        past = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        case("started", start=past, expected=("stopped", "appointment_passed"))
        for name, rid, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(self.state(rid)[:2], expected)
        self.assertEqual(self.sent, [])

    def test_phone_only_contacts_and_opted_out_customers_get_nothing(self):
        self.enable("confirmation")
        self.inbound()
        self.consent("opted_out", "MARKETING")
        rid = self.row(self.booking(), "confirmation")
        self.assertEqual(self.send().reason, "opted_out")
        with superuser() as cur:
            cur.execute("delete from public.customer_messaging_consents where customer_id = %s", (self.cust,))
            cur.execute("update public.customers set identity_kind = 'phone_only', "
                        "wa_id = 'phone:+254700000099' where id = %s", (self.cust,))
        rid2 = self.row(self.booking(self.start + timedelta(days=1)), "confirmation")
        self.assertEqual(self.send().reason, "phone_only_contact")
        self.assertEqual([self.state(rid)[:2], self.state(rid2)[:2]],
                         [("skipped", "opted_out"), ("skipped", "phone_only_contact")])
        self.assertEqual(self.sent, [])

    def test_the_bookings_switch_and_the_automation_switch_are_rechecked_at_send_time(self):
        self.enable("confirmation")
        self.inbound()
        rid = self.row(self.booking(), "confirmation")
        with superuser() as cur:
            cur.execute("update public.messaging_automations set enabled = false where tenant_id = %s",
                        (self.TENANT,))
        self.assertEqual(self.send().reason, "automation_off")
        self.enable("confirmation")
        rid2 = self.row(self.booking(self.start + timedelta(days=1)), "confirmation")
        self.set_config(enabled=False)
        self.assertEqual(self.send().reason, "bookings_off")
        self.assertEqual([self.state(rid)[0], self.state(rid2)[:2]],
                         ["skipped", ("stopped", "bookings_off")])

    def test_a_reminder_outside_the_sending_hours_waits_or_is_dropped(self):
        self.enable("reminder_2h")
        self.inbound()
        self.consent()
        now_local = datetime.now(NAIROBI)
        # a one-hour window that has already closed today -> outside the window now
        start_minutes = (now_local.hour * 60 + now_local.minute + 120) % (24 * 60)
        end_minutes = start_minutes + 60
        if end_minutes >= 24 * 60:
            start_minutes, end_minutes = 60, 120
        self.set_config(enabled=True, send_window={"start": core.format_minutes(start_minutes),
                                                  "end": core.format_minutes(end_minutes)})
        if core.in_window(datetime.now(UTC), NAIROBI, (start_minutes, end_minutes)):
            self.skipTest("clock landed inside the synthetic window")
        far = self.row(self.booking(datetime.now(UTC) + timedelta(days=3)), "reminder_2h")
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("waiting", "outside_send_window"))
        self.assertEqual(self.state(far)[0], "scheduled")
        soon = self.row(self.booking(datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=50)),
                        "reminder_2h")
        if core.in_window(datetime.now(UTC) + timedelta(minutes=50), NAIROBI, (start_minutes, end_minutes)):
            self.skipTest("window opens within the hour")
        self.assertEqual(self.send().reason, "outside_send_window")
        self.assertEqual(self.state(soon)[:2], ("skipped", "outside_send_window"))
        self.assertEqual(self.sent, [])


class ExactlyOnceTests(SenderCase):
    def test_two_pumps_racing_send_one_message(self):
        self.enable("confirmation")
        self.inbound()
        rid = self.row(self.booking(), "confirmation")
        barrier = threading.Barrier(2)
        results = []

        def run():
            barrier.wait()
            results.append(self.send())

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sorted(r.outcome for r in results), ["idle", "sent"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state(rid)[0], "sent")

    def test_an_unknown_outcome_is_never_resent(self):
        self.enable("confirmation")
        self.inbound()
        rid = self.row(self.booking(), "confirmation")
        def crash(*args, **kwargs):
            raise RuntimeError("connection reset after the provider call")

        self.assertEqual(self.send(dispatch=crash).outcome, "unknown")
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.state(rid)[0], "unknown")

    def test_a_stuck_claim_is_released_without_a_message_or_settled_from_it(self):
        self.enable("confirmation")
        self.inbound()
        released = self.row(self.booking(), "confirmation")
        with superuser() as cur:
            cur.execute("update public.booking_reminders set status = 'sending', "
                        "attempted_at = now() - interval '20 minutes' where id = %s", (released,))
        self.assertEqual(self.send().outcome, "sent")          # released, then sent once
        self.assertEqual(self.state(released)[0], "sent")
        self.assertEqual(len(self.sent), 1)
        linked = self.row(self.booking(self.start + timedelta(days=1)), "confirmation")
        with superuser() as cur:
            cur.execute("insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                        "sender_type, message_type, body_text) values (%s, %s, %s, 'outbound', 'system', "
                        "'text', 'x') returning id", (self.TENANT, TENANT_ONE_CHANNEL_ID, self.conv))
            message = cur.fetchone()[0]
            cur.execute("update public.booking_reminders set status = 'sending', message_id = %s, "
                        "attempted_at = now() - interval '20 minutes' where id = %s", (message, linked))
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.state(linked)[0], "unknown")     # never resent
        self.assertEqual(len(self.sent), 1)

    def test_a_cancellation_between_claim_and_send_is_caught_by_the_guard(self):
        self.enable("reminder_24h")
        self.inbound()
        self.consent()
        booking = self.booking()
        rid = self.row(booking, "reminder_24h")
        real = outbound_dispatch.dispatch_reply

        def cancel_then_dispatch(*args, **kwargs):
            with superuser() as cur:
                cur.execute("update public.bookings set status = 'cancelled', cancelled_at = now(), "
                            "cancelled_by_type = 'staff' where id = %s", (booking,))
            return real(*args, **kwargs)

        result = self.send(dispatch=cancel_then_dispatch)
        self.assertEqual((result.outcome, result.reason), ("stopped", "booking_cancelled"))
        self.assertEqual(self.state(rid)[:2], ("stopped", "booking_cancelled"))
        self.assertEqual(self.sent, [])

    def test_the_pump_sends_booking_messages_in_a_bounded_batch(self):
        self.enable("confirmation")
        self.inbound()
        for day in range(3):
            self.row(self.booking(self.start + timedelta(days=day)), "confirmation")
        with patch.object(sender, "BATCH", 2):
            results = automation_pump.run_once(self.settings)
        self.assertEqual([r.outcome for r in results if isinstance(r, sender.Result)], ["sent", "sent"])
        results = automation_pump.run_once(self.settings)
        self.assertIn("sent", [r.outcome for r in results if isinstance(r, sender.Result)])
        self.assertEqual(len(self.sent), 3)


class RemindTapTests(SenderCase):
    def tap(self, booking, customer=None, wamid="wamid.tap-remind"):
        return sender.handle_remind_tap(self.settings, self.TENANT, customer_id=customer or self.cust,
                                        booking_id=booking, evidence_message_id=wamid)

    def utility(self):
        return self.rows("select status, source, recorded_by from public.customer_messaging_consents "
                         "where customer_id = %s and category = 'UTILITY' order by recorded_at",
                         (self.cust,))

    def test_the_tap_records_a_utility_opt_in_with_the_tap_as_evidence_once(self):
        booking = self.booking()
        self.assertIn("We'll remind you", self.tap(booking))
        [(status, source, by)] = self.utility()
        self.assertEqual((status, by), ("opted_in", None))
        self.assertIn("wamid.tap-remind", source)
        self.assertEqual(self.rows("select count(*) from public.customer_messaging_consents "
                                   "where customer_id = %s and category = 'MARKETING'", (self.cust,))[0][0], 0)
        self.assertIn("all set", self.tap(booking, wamid="wamid.tap-again"))
        self.assertEqual(len(self.utility()), 1)

    def test_a_foreign_booking_or_an_opted_out_customer_changes_nothing(self):
        other = self.booking()
        with superuser() as cur:
            cur.execute("update public.bookings set customer_id = %s where id = %s", (self.customer, other))
        self.assertIn("nothing was changed", self.tap(other))
        mine = self.booking(self.start + timedelta(days=1))
        self.consent("opted_out")
        self.assertIn("unsubscribed", self.tap(mine))
        self.assertEqual([r[0] for r in self.utility()], ["opted_out"])

    def test_after_the_tap_the_reminder_goes_out_and_stop_blocks_it_again(self):
        self.enable("reminder_2h")
        self.inbound()
        booking = self.booking()
        self.tap(booking)
        self.row(booking, "reminder_2h")
        self.assertEqual(self.send().outcome, "sent")
        self.consent("opted_out")
        rid = self.row(booking, "reminder_24h")
        self.enable("reminder_24h")
        self.assertEqual(self.send().reason, "opted_out")
        self.assertEqual(self.state(rid)[:2], ("skipped", "opted_out"))


class RemindWebhookTests(unittest.TestCase):
    setUp = consent_tests.ConsentWebhookTests.setUp
    _make_app = consent_tests.ConsentWebhookTests._make_app
    _fake_dispatch = consent_tests.ConsentWebhookTests._fake_dispatch
    _state = consent_tests.ConsentWebhookTests._state
    _post_payload = consent_tests.ConsentWebhookTests._post_payload

    def test_the_remind_me_tap_is_handled_in_any_mode_and_answered_as_a_notice(self):
        booking = str(uuid.uuid4())
        self._state(("human_active", True))
        with patch("platform_admin.routes.booking_reminders_service.handle_remind_tap",
                   return_value="Done. We'll remind you before your appointment.") as handle:
            response = self._post_payload(consent_tests._button_payload(
                f"booking.v1.remind.{booking}", "Remind me"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["booking_remind"])
        self.assertEqual(handle.call_args.kwargs["booking_id"], booking)
        self.assertEqual(handle.call_args.kwargs["evidence_message_id"], "wamid.tap-1")
        self.stubs["engine"].assert_not_called()
        [dispatched] = self.dispatched
        self.assertTrue(dispatched["notice"])
        self.assertEqual(dispatched["sender_type"], "system")
        self.assertIn("We'll remind you", self.stubs["send"].call_args.kwargs["text"])


# ====================================================================================== dashboard
class DashboardTests(DashboardCase):
    def automations_page(self):
        return self.html(self.client.get(f"/t/{T1}/automations"))

    def test_the_booking_messages_card_appears_only_with_bookings_on(self):
        page = self.automations_page()
        self.assertIn("Booking messages", page)
        for label in ("Booking confirmations", "24-hour booking reminders", "2-hour booking reminders",
                      "Booking cancellation notices", "Booking reschedule notices"):
            self.assertIn(label, page)
        self.set_model("products")
        self.assertNotIn("Booking messages", self.automations_page())

    def test_the_owner_switches_a_booking_message_on(self):
        response = self.client.post(f"/t/{T1}/automations/booking_reminder_2h/settings",
                                    data={"csrf_token": consent_csrf(), "enabled": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("select enabled from public.messaging_automations where tenant_id = %s "
                                   "and kind = 'booking_reminder_2h'", (T1,)), [(True,)])

    def test_booking_starters_and_use_for_buttons_follow_the_bookings_switch(self):
        page = self.html(self.client.get(f"/t/{T1}/templates/new"))
        self.assertIn("Booking reminder", page)
        self.set_model("products")
        page = self.html(self.client.get(f"/t/{T1}/templates/new"))
        self.assertNotIn("Booking reminder", page)
        self.assertIn("Appointment reminder", page)

    def test_the_settings_page_saves_the_sending_hours(self):
        form = {"slot_granularity_minutes": "15", "min_notice_minutes": "60", "max_advance_days": "60",
                "cancellation_cutoff_hours": "2", "approval": "auto",
                "send_window_start": "08:00", "send_window_end": "20:30"}
        response = self.post("/settings", **form)
        self.assertEqual(response.status_code, 302, self.html(response)[:300])
        self.assertEqual(self.config()["bookings"]["send_window"], {"start": "08:00", "end": "20:30"})
        self.assertIn('value="08:00"', self.html(self.get("/settings")))
        response = self.post("/settings", **{**form, "send_window_end": "08:30"})
        self.assertIn("at least one hour", self.html(response))

    def test_the_booking_detail_lists_the_messages_and_their_reasons(self):
        with superuser() as cur:
            cur.execute("insert into public.messaging_automations (tenant_id, kind, enabled) values "
                        "(%s, 'booking_reminder_2h', true)", (T1,))
        booking = self.book(at(MON8, 10))
        self.call(b.cancel_booking, str(booking["id"]), OWNER, now=NOW)
        page = self.html(self.get(f"/{booking['id']}"))
        self.assertIn("Messages to the customer", page)
        self.assertIn("2-hour reminder", page)
        self.assertIn("The booking was cancelled", page)
        self.assertIn("2-hour reminder scheduled for", page)            # history line

    def test_staff_cannot_record_consent_for_a_phone_only_contact(self):
        with superuser() as cur:
            cur.execute("update public.customers set identity_kind = 'phone_only', "
                        "wa_id = 'phone:+254700000098' where id = %s", (self.customer,))
        with self.assertRaises(ServiceError) as caught:
            mt.record_consent(self.settings, T1, OWNER.user_id, self.customer, "UTILITY", "opted_in",
                              "Told us at the counter")
        self.assertEqual(caught.exception.status, 409)


def consent_csrf():
    from tests.test_bookings_dashboard import CSRF
    return CSRF


# T1061: Message templates, Automations, Broadcasts and Bot Studio are admin-only on the business
# dashboard (business_scope.py; covered in tests/test_business_dashboard_t1061.py). These tests
# exercise those pages' own behaviour (services, gating, rendering) through their original
# routes, so the redirect is switched off for this module only.
def setUpModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    global _SCOPE_SNAPSHOT
    _SCOPE_SNAPSHOT = dict(business_scope.ADMIN_ONLY_STEMS)
    business_scope.ADMIN_ONLY_STEMS.clear()


def tearDownModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    business_scope.ADMIN_ONLY_STEMS.update(_SCOPE_SNAPSHOT)


if __name__ == "__main__":
    unittest.main()
