"""Bookings Phase 5b (migration 0063): post-appointment follow-up and rebook reminders.

* unit: the kind map, the bounded settings (hours 1-72, days 7-365), the send-window shift (later,
  never earlier), reason labels and starters;
* scheduling (real core functions, RLS and triggers on tenant one): one follow-up per booking, due at
  the configured hours, never for cancelled / no-show bookings, rebook from the service interval,
  every "not scheduled" reason, status corrections, idempotency, the caps, tenant isolation;
* sending (real sender and dispatch boundary; only the HTTPS call to Meta is faked): MARKETING consent
  (a UTILITY opt-in is never enough), the assigned approved template (never free text), the send window,
  every stop reason with its recorded reason, exactly one message;
* the dashboard: Automations page, booking detail, Services page field (owner only), settings field.

Everything is fictional (names, +2547000000xx-style numbers); no message leaves the machine.
"""

from __future__ import annotations

import json
import re
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from platform_admin.services import automations as am
from platform_admin.services import booking_reminders as sender
from platform_admin.services import message_templates as mt
from saas import booking_reminders as core
from saas import bookings as b
from saas.tenant_context import tenant_transaction
from tests.saas_test_support import (
    TENANT_ONE_CHANNEL_ID, TENANT_ONE_STAFF_USER_ID, TENANT_TWO_ID, app_backend_test_url)
from tests.test_booking_reminders import ReminderDbCase, SenderCase, local
from tests.test_bookings_dashboard import T1, DashboardCase
from tests.test_bookings_db import MON8, NOW, OWNER, at, superuser

UTC = timezone.utc
NAIROBI = ZoneInfo("Africa/Nairobi")
REPO = Path(__file__).resolve().parent.parent
MIGRATION = (REPO / "db" / "migrations" / "0063_booking_followup_rebook.sql").read_text(encoding="utf-8")
WIDE = (0, 24 * 60 - 1)


# =========================================================================================== unit
class UnitTests(unittest.TestCase):
    def test_the_new_kinds_are_in_the_kind_map_and_the_migration(self):
        self.assertEqual(core.BOOKING_KIND_MAP["followup"][:2], ("booking_followup", "booking_followup"))
        self.assertEqual(core.BOOKING_KIND_MAP["rebook"][:2], ("booking_rebook", "booking_rebook"))
        self.assertEqual(core.POST_VISIT_KINDS, ("followup", "rebook"))
        for kind in ("followup", "rebook"):
            self.assertIn(f"'{kind}'", MIGRATION)
        for kind in ("booking_followup", "booking_rebook"):
            self.assertIn(kind, am.BOOKING_KINDS)
            self.assertIn(kind, am.KIND_LABELS)
            self.assertIn(kind, am.USE_LABELS)
            self.assertIn("service_name", am.VARIABLES[kind])
            self.assertGreaterEqual(MIGRATION.count(f"'{kind}'"), 2)    # automations and events CHECKs
        # Additive only: nothing is dropped except the constraints it re-adds, nothing is deleted.
        self.assertNotRegex(MIGRATION.lower(), r"drop\s+(table|column|index|function)|truncate|delete\s+from|"
                                               r"update\s+public\.")

    def test_every_reason_has_an_owner_label(self):
        reasons = {"booking_changed", "no_marketing_consent", "already_rebooked", "service_inactive",
                   "no_rebook_interval", "interval_cap", "outside_send_window", "opted_out",
                   "automation_off", "template_unavailable"}
        self.assertEqual(sorted(r for r in reasons if r not in am.REASON_LABELS), [])
        self.assertTrue({"booking_changed", "already_rebooked", "service_inactive"} <= sender.STOP_REASONS)

    def test_followup_hours_are_bounded_with_a_default_of_three(self):
        def hours(value):
            return core.followup_after_hours({"bookings": {"followup_after_hours": value}})

        self.assertEqual(core.followup_after_hours({}), 3)
        self.assertEqual((hours(1), hours(24), hours(72)), (1, 24, 72))
        for bad in (0, 73, -5, True, "5", 2.5, None, [3]):
            with self.subTest(bad=bad):
                self.assertEqual(hours(bad), 3)

    def test_rebook_days_are_bounded_and_missing_means_none(self):
        for good in (7, 28, 365):
            self.assertEqual(core.rebook_after_days({"rebook_after_days": good}), good)
        for bad in (6, 366, 0, True, "28", 28.5, None, [28]):
            with self.subTest(bad=bad):
                self.assertIsNone(core.rebook_after_days({"rebook_after_days": bad}))
        self.assertIsNone(core.rebook_after_days({}))
        self.assertIsNone(core.rebook_after_days(None))

    def test_the_send_window_shift_only_moves_later(self):
        window = core.DEFAULT_WINDOW
        inside = local(10, 14)
        self.assertEqual(core.into_window_later(inside, NAIROBI, window), inside)
        self.assertEqual(core.into_window_later(local(10, 22), NAIROBI, window), local(11, 7))   # after close
        self.assertEqual(core.into_window_later(local(10, 3), NAIROBI, window), local(10, 7))    # before open
        self.assertEqual(core.into_window_later(local(10, 7), NAIROBI, window), local(10, 7))
        self.assertEqual(core.into_window_later(local(10, 21), NAIROBI, window), local(10, 21))
        for hour in range(24):
            moved = core.into_window_later(local(10, hour), NAIROBI, window)
            self.assertGreaterEqual(moved, local(10, hour))
            self.assertTrue(core.in_window(moved, NAIROBI, window))

    def test_the_starters_are_marketing_with_an_opt_out_and_fill_only_known_variables(self):
        for key, kind in (("booking_followup", "booking_followup"), ("booking_rebook", "booking_rebook")):
            starter = mt.BOOKING_STARTERS[key]
            self.assertEqual(starter["category"], "MARKETING")
            self.assertEqual(starter["footer_text"], "Reply STOP to opt out")
            names = set(mt.placeholders(starter["body_text"]))
            self.assertEqual(names - set(am.VARIABLES[kind]), set())
            self.assertEqual(names, {v["name"] for v in starter["variables"]})
            self.assertFalse(re.match(r"\s*\{\{", starter["body_text"]))
            self.assertFalse(starter["body_text"].rstrip().endswith("}}"))

    def test_settings_validation_for_the_hours(self):
        with self.assertRaises(b.InvalidInput):
            b.update_settings("t", {"followup_after_hours": 73})
        with self.assertRaises(b.InvalidInput):
            b.update_settings("t", {"followup_after_hours": True})
        self.assertEqual(b.parse_settings({"bookings": {"followup_after_hours": 9}}, "UTC")
                         .followup_after_hours, 9)
        self.assertEqual(b.parse_settings({}, "UTC").followup_after_hours, 3)


# ====================================================================================== scheduling
class PostVisitCase(ReminderDbCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._clean_events)

    def _clean_events(self):
        with superuser() as cur:
            cur.execute("delete from public.automation_events where tenant_id = %s "
                        "and kind in ('booking_followup', 'booking_rebook')", (self.TENANT,))

    def complete(self, booking, when=None):
        return self.call(b.set_status, str(booking["id"]), "completed", OWNER, now=when or at(MON8, 11))

    def set_interval(self, days, service=None):
        self.call(b.update_service, service or self.sid, name="Haircut", duration_minutes=60,
                  rebook_after_days=days)

    def events(self, kind, event="not_scheduled"):
        return [(r[0], r[1]) for r in self.rows(
            "select event, reason from public.automation_events where tenant_id = %s and kind = %s "
            "and event = %s order by id", (self.TENANT, kind, event))]

    def kinds(self, booking):
        return sorted((r["kind"], r["status"], r["reason"]) for r in self.reminder_rows(str(booking["id"])))


class FollowupSchedulingTests(PostVisitCase):
    def test_nothing_changes_while_the_automations_are_off(self):
        self.set_interval(28)
        booking = self.book(at(MON8, 10))
        self.complete(booking)
        self.assertEqual(self.reminder_rows(), [])
        self.assertEqual(self.rows("select count(*) from public.automation_events where tenant_id = %s "
                                   "and kind in ('booking_followup', 'booking_rebook')",
                                   (self.TENANT,)), [(0,)])
        self.assertEqual(self.rows("select count(*) from public.messaging_automations where tenant_id = %s "
                                   "and kind in ('booking_followup', 'booking_rebook')",
                                   (self.TENANT,)), [(0,)])

    def test_completing_a_booking_schedules_one_followup_three_hours_later(self):
        self.enable("followup")
        booking = self.book(at(MON8, 10))
        self.complete(booking, at(MON8, 11))
        rows = self.reminder_rows(str(booking["id"]))
        self.assertEqual([(r["kind"], r["status"], r["reason"]) for r in rows],
                         [("followup", "scheduled", None)])
        self.assertEqual(rows[0]["due_at"], at(MON8, 14))
        self.assertEqual(rows[0]["anchor"], at(MON8, 10))
        self.assertEqual(self.events("booking_followup", "scheduled")[0][0], "scheduled")
        history = [r[0] for r in self.rows("select event from public.booking_events where booking_id = %s "
                                           "order by id", (str(booking["id"]),))]
        self.assertIn("reminder_scheduled", history)

    def test_the_delay_follows_the_setting_and_the_send_window(self):
        self.enable("followup")
        self.set_config(enabled=True, followup_after_hours=6)
        booking = self.book(at(MON8, 10))
        self.complete(booking, at(MON8, 11))
        self.assertEqual(self.reminder_rows()[0]["due_at"], at(MON8, 17))
        # 22:00 + 6 h = 04:00 -> the next window opening (07:00), never earlier
        late = self.book(at(MON8 + 1, 10), customer=self.customer2)
        self.complete(late, at(MON8 + 1, 22))
        due = {r["anchor"]: r["due_at"] for r in self.reminder_rows()}
        self.assertEqual(due[at(MON8 + 1, 10)], at(MON8 + 2, 7))

    def test_out_of_range_settings_fall_back_to_three_hours(self):
        self.enable("followup")
        self.set_config(enabled=True, followup_after_hours=500)
        booking = self.book(at(MON8, 10))
        self.complete(booking, at(MON8, 11))
        self.assertEqual(self.reminder_rows()[0]["due_at"], at(MON8, 14))

    def test_re_completing_never_creates_a_second_row(self):
        self.enable("followup", "rebook")
        self.set_interval(28)
        booking = self.book(at(MON8, 10))
        self.complete(booking)
        self.call(b.set_status, str(booking["id"]), "no_show", OWNER, now=at(MON8, 12))
        self.assertEqual({(r["kind"], r["status"], r["reason"]) for r in self.reminder_rows()},
                         {("followup", "stopped", "booking_changed"),
                          ("rebook", "stopped", "booking_changed")})
        self.complete(booking, at(MON8, 13))
        self.assertEqual({(r["kind"], r["status"]) for r in self.reminder_rows()},
                         {("followup", "scheduled"), ("rebook", "scheduled")})
        self.assertEqual(len(self.reminder_rows()), 2)
        # a replayed hook adds nothing either
        with tenant_transaction(self.TENANT, app_backend_test_url()) as cur:
            updated = b._fetch_booking(cur, str(booking["id"]), lock=False)
            core.on_completed(cur, updated, NAIROBI, core.DEFAULT_WINDOW, at(MON8, 13), 3)
        self.assertEqual(len(self.reminder_rows()), 2)

    def test_a_sent_followup_is_never_scheduled_again(self):
        self.enable("followup")
        booking = self.book(at(MON8, 10))
        self.complete(booking)
        self.rows("update public.booking_reminders set status = 'sent', settled_at = now() "
                  "where booking_id = %s returning 1", (str(booking["id"]),))
        self.call(b.set_status, str(booking["id"]), "no_show", OWNER, now=at(MON8, 12))
        self.complete(booking, at(MON8, 13))
        rows = self.reminder_rows()
        self.assertEqual([(r["kind"], r["status"]) for r in rows], [("followup", "sent")])

    def test_the_database_allows_one_followup_per_booking(self):
        import psycopg  # noqa: PLC0415

        booking = self.book(at(MON8, 10))
        sql = ("insert into public.booking_reminders (tenant_id, booking_id, kind, customer_id, "
               "anchor_start_at, due_at) values (%s, %s, 'followup', %s, %s, now())")
        with superuser() as cur:
            cur.execute(sql, (self.TENANT, str(booking["id"]), self.customer, at(MON8, 10)))
        with self.assertRaises(psycopg.errors.UniqueViolation), superuser() as cur:
            cur.execute(sql, (self.TENANT, str(booking["id"]), self.customer, at(MON8, 11)))

    def test_never_for_cancelled_or_no_show_bookings(self):
        self.enable("followup", "rebook")
        self.set_interval(28)
        cancelled = self.book(at(MON8, 10))
        self.call(b.cancel_booking, str(cancelled["id"]), OWNER, now=NOW)
        no_show = self.book(at(MON8, 12), customer=self.customer2)
        self.call(b.set_status, str(no_show["id"]), "no_show", OWNER, now=at(MON8, 14))
        self.assertEqual(self.reminder_rows(), [])
        with self.assertRaises(b.InvalidTransition):
            self.call(b.set_status, str(cancelled["id"]), "completed", OWNER, now=at(MON8, 14))
        self.assertEqual(self.reminder_rows(), [])

    def test_pending_followups_stop_when_the_booking_is_corrected(self):
        self.enable("followup", "rebook")
        self.set_interval(28)
        booking = self.book(at(MON8, 10))
        self.complete(booking)
        self.assertEqual(len(self.reminder_rows()), 2)
        self.call(b.set_status, str(booking["id"]), "no_show", OWNER, now=at(MON8, 12))
        self.assertEqual(self.kinds(booking), [("followup", "stopped", "booking_changed"),
                                               ("rebook", "stopped", "booking_changed")])
        self.assertEqual(sorted(self.events("booking_followup", "stopped")), [("stopped", "booking_changed")])
        history = self.rows("select detail->>'reason' from public.booking_events where booking_id = %s "
                            "and event = 'reminder_stopped' order by id", (str(booking["id"]),))
        self.assertEqual({r[0] for r in history}, {"booking_changed"})


class RebookSchedulingTests(PostVisitCase):
    def test_rebook_is_scheduled_from_the_service_interval(self):
        self.enable("rebook")
        self.set_interval(28)
        booking = self.book(at(MON8, 10))
        self.complete(booking, at(MON8, 11))
        rows = self.reminder_rows(str(booking["id"]))
        self.assertEqual([(r["kind"], r["status"]) for r in rows], [("rebook", "scheduled")])
        self.assertEqual(rows[0]["due_at"], at(MON8, 11) + timedelta(days=28))

    def test_rebook_is_sent_inside_the_send_window(self):
        self.enable("rebook")
        self.set_interval(10)
        booking = self.book(at(MON8, 10))
        self.complete(booking, at(MON8, 22))
        due = self.reminder_rows()[0]["due_at"]
        self.assertTrue(core.in_window(due, NAIROBI, core.DEFAULT_WINDOW))
        self.assertEqual(due, at(MON8 + 11, 7))

    def test_no_interval_means_no_rebook_and_says_why(self):
        self.enable("rebook")
        booking = self.book(at(MON8, 10))
        self.complete(booking)
        self.assertEqual(self.reminder_rows(), [])
        self.assertEqual(self.events("booking_rebook"), [("not_scheduled", "no_rebook_interval")])
        shown = self.rows("select detail->>'reason' from public.booking_events where booking_id = %s "
                          "and event = 'reminder_skipped'", (str(booking["id"]),))
        self.assertEqual(shown, [("no_rebook_interval",)])

    def test_an_out_of_range_interval_in_the_data_counts_as_none(self):
        self.enable("rebook")
        with superuser() as cur:
            cur.execute("update public.booking_services set attributes = %s where id = %s",
                        (json.dumps({"rebook_after_days": 3, "other": "kept"}), self.sid))
        booking = self.book(at(MON8, 10))
        self.complete(booking)
        self.assertEqual(self.reminder_rows(), [])
        self.assertEqual(self.events("booking_rebook"), [("not_scheduled", "no_rebook_interval")])

    def test_a_later_booking_means_already_rebooked(self):
        self.enable("rebook")
        self.set_interval(28)
        first = self.book(at(MON8, 10))
        later = self.book(at(MON8 + 7, 10))
        self.complete(first)
        self.assertEqual(self.reminder_rows(), [])
        self.assertEqual(self.events("booking_rebook"), [("not_scheduled", "already_rebooked")])
        # a cancelled later booking does not count
        self.call(b.cancel_booking, str(later["id"]), OWNER, now=NOW)
        other = self.book(at(MON8 + 1, 10), customer=self.customer2)
        self.complete(other, at(MON8 + 1, 11))
        self.assertEqual([r["kind"] for r in self.reminder_rows(str(other["id"]))], ["rebook"])

    def test_an_inactive_service_is_not_rebooked(self):
        self.enable("rebook")
        self.set_interval(28)
        booking = self.book(at(MON8, 10))
        self.call(b.set_service_active, self.sid, False)
        self.complete(booking)
        self.assertEqual(self.reminder_rows(), [])
        self.assertEqual(self.events("booking_rebook"), [("not_scheduled", "service_inactive")])

    def test_one_rebook_per_customer_per_service_per_interval(self):
        self.enable("rebook")
        self.set_interval(28)
        first = self.book(at(MON8, 10))
        self.complete(first, at(MON8, 11))
        with superuser() as cur:       # the first reminder went out
            cur.execute("update public.booking_reminders set status = 'sent', settled_at = %s "
                        "where booking_id = %s", (at(MON8, 8) + timedelta(days=28), str(first["id"])))
        second = self.book(at(MON8 + 2, 10))      # another visit, completed soon after
        self.complete(second, at(MON8 + 2, 11))
        self.assertEqual([r["kind"] for r in self.reminder_rows(str(second["id"]))], [])
        # still capped: sent on day 36 (8 + 28), the second would be due day 38 -> inside one interval
        self.assertEqual(self.events("booking_rebook"), [("not_scheduled", "interval_cap")])

    def test_two_pending_rebooks_leave_the_latest_one_to_send(self):
        """The earlier booking's pending reminder stops itself at send time (already_rebooked), so
        scheduling the later one is not blocked by it."""
        self.enable("rebook")
        self.set_interval(28)
        first = self.book(at(MON8, 10))
        second = self.book(at(MON8 + 2, 10))
        # `first` completes while `second` already exists -> not scheduled; `second` is scheduled
        self.complete(first, at(MON8, 11))
        self.complete(second, at(MON8 + 2, 11))
        self.assertEqual([r["kind"] for r in self.reminder_rows(str(first["id"]))], [])
        self.assertEqual([r["kind"] for r in self.reminder_rows(str(second["id"]))], ["rebook"])


class IsolationTests(PostVisitCase):
    """The new queries only ever see the connected tenant's rows (tenant two sees nothing)."""

    def test_the_new_queries_are_scoped_to_the_tenant(self):
        self.enable("followup", "rebook")
        self.set_interval(28)
        first = self.book(at(MON8, 10))
        self.book(at(MON8 + 7, 10))
        self.complete(first)
        url = app_backend_test_url()
        booking_id, start = str(first["id"]), at(MON8, 10)
        with tenant_transaction(self.TENANT, url) as cur:
            self.assertTrue(core.rebooked_later(cur, booking_id, self.customer, self.sid, start))
            cur.execute("select count(*) from public.booking_reminders where kind in ('followup','rebook')")
            self.assertEqual(cur.fetchone()[0], 1)
        with tenant_transaction(TENANT_TWO_ID, url) as cur:
            self.assertFalse(core.rebooked_later(cur, booking_id, self.customer, self.sid, start))
            self.assertFalse(core.rebook_cap_hit(cur, booking_id, self.customer, self.sid, 28, NOW))
            self.assertEqual(core.on_status_corrected(cur, booking_id), 0)
            cur.execute("select count(*) from public.booking_reminders")
            self.assertEqual(cur.fetchone()[0], 0)
            cur.execute("select count(*) from public.messaging_automations where kind like 'booking_%'")
            self.assertEqual(cur.fetchone()[0], 0)
        # tenant two's correction attempt left tenant one's pending rows alone
        self.assertEqual({r["status"] for r in self.reminder_rows(booking_id)}, {"scheduled"})

    def test_the_other_tenants_automation_switch_does_not_schedule_this_tenants_rows(self):
        with superuser() as cur:
            cur.execute("insert into public.messaging_automations (tenant_id, kind, enabled) "
                        "values (%s, 'booking_followup', true) on conflict (tenant_id, kind) "
                        "do update set enabled = true", (TENANT_TWO_ID,))
        self.addCleanup(lambda: self.rows("delete from public.messaging_automations where tenant_id = %s "
                                          "and kind like 'booking%%' returning 1", (TENANT_TWO_ID,)))
        booking = self.book(at(MON8, 10))
        self.complete(booking)
        self.assertEqual(self.reminder_rows(), [])


# ========================================================================================= sending
class PostVisitSenderCase(SenderCase):
    """A completed booking in the past, a WhatsApp customer and a MARKETING template."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self._clean_events)
        self.past = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)

    def _clean_events(self):
        with superuser() as cur:
            cur.execute("delete from public.automation_events where tenant_id = %s "
                        "and kind in ('booking_followup', 'booking_rebook')", (self.TENANT,))

    def marketing_template(self, body="Hello {{customer_name}}, thank you for visiting {{business_name}} "
                                      "for your {{service_name}}. Reply here to book again."):
        template_id = self.template(body)
        with superuser() as cur:
            cur.execute("select name, variables from public.whatsapp_templates where id = %s", (template_id,))
            name, variables = cur.fetchone()
            draft = {"name": name, "language": "en", "category": "MARKETING", "header_text": None,
                     "body_text": body, "footer_text": None, "variables": variables,
                     "channel_id": TENANT_ONE_CHANNEL_ID}
            digest = mt.content_hash(draft)
            cur.execute("update public.whatsapp_templates set category = 'MARKETING', content_hash = %s, "
                        "approved_hash = %s where id = %s", (digest, digest, template_id))
        return template_id

    def ready(self, kind="followup", *, status="completed", start=None, interval=28, marketing=True,
              template=True):
        """Everything needed for a send, then the due row. Returns (booking, reminder id)."""
        template_id = self.marketing_template() if template else None
        self.enable(kind, template_id=template_id)
        if interval is not None:
            with superuser() as cur:
                cur.execute("update public.booking_services set attributes = %s where id = %s",
                            (json.dumps({"rebook_after_days": interval}), self.sid))
        if marketing:
            self.consent(category="MARKETING")
        self.inbound()           # the 24-hour window is open: the template is still the only way
        booking = self.booking(start=start or self.past, status=status)
        return booking, self.row(booking, kind)

    def sent_template(self):
        self.assertEqual(len(self.sent), 1, self.sent)
        return self.sent[0]


class SendingTests(PostVisitSenderCase):
    def test_a_followup_goes_out_as_the_approved_template_never_as_free_text(self):
        booking, rid = self.ready("followup")
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("sent", None), result)
        message = self.sent_template()
        self.assertEqual(message["type"], "template")
        self.assertIn("Haircut", json.dumps(message))
        self.assertEqual(self.state(rid)[:3], ("sent", None, True))
        self.assertEqual(self.send().outcome, "idle")          # exactly once
        self.assertEqual(len(self.sent), 1)
        events = [r[0] for r in self.rows("select event from public.automation_events where tenant_id = %s "
                                          "and kind = 'booking_followup' order by id", (self.TENANT,))]
        self.assertIn("sent", events)

    def test_a_rebook_reminder_goes_out_as_the_approved_template(self):
        booking, rid = self.ready("rebook")
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("sent", None), result)
        self.assertEqual(self.sent_template()["type"], "template")
        self.assertEqual(self.state(rid)[0], "sent")

    def test_marketing_consent_is_required_and_utility_consent_is_never_enough(self):
        for kind in ("followup", "rebook"):
            with self.subTest(kind=kind):
                booking, rid = self.ready(kind, marketing=False, start=self.past - timedelta(days=3))
                self.consent(category="UTILITY")
                self.assertEqual(self.send().reason, "no_marketing_consent")
                self.assertEqual(self.state(rid)[:2], ("skipped", "no_marketing_consent"))
        self.assertEqual(self.sent, [])

    def test_an_opt_out_blocks_even_with_a_marketing_opt_in(self):
        booking, rid = self.ready("followup")
        self.consent("opted_out", category="UTILITY")
        self.assertEqual(self.send().reason, "opted_out")
        self.assertEqual(self.state(rid)[:2], ("skipped", "opted_out"))
        self.assertEqual(self.sent, [])

    def test_a_marketing_opt_out_wins_over_an_earlier_opt_in(self):
        booking, rid = self.ready("rebook")
        self.consent("opted_out", category="MARKETING")
        self.assertEqual(self.send().reason, "opted_out")
        self.assertEqual(self.sent, [])

    def test_without_an_assigned_approved_template_nothing_is_sent_and_the_owner_is_told(self):
        booking, rid = self.ready("followup", template=False)
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("skipped", "template_unavailable"))
        self.assertEqual(self.state(rid)[:2], ("skipped", "template_unavailable"))
        self.assertEqual(self.sent, [])
        attention = self.rows("select attention from public.messaging_automations where tenant_id = %s "
                              "and kind = 'booking_followup'", (self.TENANT,))[0][0]
        self.assertIn("no approved template", attention)

    def test_an_unapproved_template_is_not_used(self):
        booking, rid = self.ready("followup")
        with superuser() as cur:
            cur.execute("update public.whatsapp_templates set status = 'pending', meta_status = 'PENDING' "
                        "where tenant_id = %s "
                        "and name like 'bk_test_%%'", (self.TENANT,))
        self.assertEqual(self.send().reason, "template_unavailable")
        self.assertEqual(self.sent, [])

    def test_the_automation_must_be_enabled_at_send_time(self):
        for kind in ("followup", "rebook"):
            with self.subTest(kind=kind):
                booking, rid = self.ready(kind, start=self.past - timedelta(days=5))
                with superuser() as cur:
                    cur.execute("update public.messaging_automations set enabled = false "
                                "where tenant_id = %s and kind = %s", (self.TENANT, core.automation_kind(kind)))
                self.assertEqual(self.send().reason, "automation_off")
                self.assertEqual(self.state(rid)[:2], ("skipped", "automation_off"))
        self.assertEqual(self.sent, [])

    def test_bookings_off_stops_everything(self):
        booking, rid = self.ready("followup")
        self.set_config(enabled=False)
        self.assertEqual(self.send().reason, "bookings_off")
        self.assertEqual(self.state(rid)[:2], ("stopped", "bookings_off"))
        self.assertEqual(self.sent, [])

    def test_phone_only_contacts_get_nothing(self):
        booking, rid = self.ready("followup")
        with superuser() as cur:
            cur.execute("update public.customers set identity_kind = 'phone_only', wa_id = %s where id = %s",
                        ("phone:+254700000097", self.cust))
        self.assertEqual(self.send().reason, "phone_only_contact")
        self.assertEqual(self.sent, [])

    def test_outside_the_send_window_it_waits_and_says_why_then_goes_out(self):
        booking, rid = self.ready("followup")
        now_local = datetime.now(NAIROBI)
        start_minutes = (now_local.hour * 60 + now_local.minute + 120) % (24 * 60)
        end_minutes = start_minutes + 60
        if end_minutes >= 24 * 60:
            start_minutes, end_minutes = 60, 120
        if core.in_window(datetime.now(UTC), NAIROBI, (start_minutes, end_minutes)):
            self.skipTest("clock landed inside the synthetic window")
        self.set_config(enabled=True, send_window={"start": core.format_minutes(start_minutes),
                                                  "end": core.format_minutes(end_minutes)})
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("waiting", "outside_send_window"))
        self.assertEqual(self.state(rid)[0], "scheduled")
        self.assertEqual(self.sent, [])
        deferred = self.rows("select reason, detail->>'due_at' from public.automation_events "
                             "where tenant_id = %s and kind = 'booking_followup' and event = 'deferred'",
                             (self.TENANT,))
        self.assertEqual(deferred[0][0], "outside_send_window")
        due = self.rows("select due_at from public.booking_reminders where id = %s", (rid,))[0][0]
        self.assertTrue(core.in_window(due, NAIROBI, (start_minutes, end_minutes)))
        self.assertGreater(due, datetime.now(UTC))
        # the window opens: the same row goes out
        self.set_config(enabled=True, send_window={"start": "00:00", "end": "23:59"})
        with superuser() as cur:
            cur.execute("update public.booking_reminders set due_at = now() - interval '1 minute' "
                        "where id = %s", (rid,))
        self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(len(self.sent), 1)

    def test_cancelled_and_corrected_bookings_are_never_followed_up(self):
        day = 2
        for status, reason in (("cancelled", "booking_cancelled"), ("no_show", "booking_changed"),
                               ("confirmed", "booking_changed")):
            for kind in ("followup", "rebook"):
                day += 1
                with self.subTest(status=status, kind=kind):
                    booking, rid = self.ready(kind, status=status, start=self.past - timedelta(days=day))
                    self.assertEqual(self.send().reason, reason)
                    self.assertEqual(self.state(rid)[:2], ("stopped", reason))
        self.assertEqual(self.sent, [])

    def test_a_too_old_followup_is_dropped(self):
        booking, rid = self.ready("followup")
        with superuser() as cur:
            cur.execute("update public.booking_reminders set due_at = now() - interval '3 days' where id = %s",
                        (rid,))
        self.assertEqual(self.send().reason, "too_late")
        self.assertEqual(self.sent, [])


class RebookSendingTests(PostVisitSenderCase):
    def test_a_later_booking_stops_the_rebook_as_already_rebooked(self):
        booking, rid = self.ready("rebook")
        self.booking(start=datetime.now(UTC).replace(microsecond=0) + timedelta(days=10))
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("stopped", "already_rebooked"))
        self.assertEqual(self.state(rid)[:2], ("stopped", "already_rebooked"))
        self.assertEqual(self.sent, [])

    def test_a_cancelled_later_booking_does_not_stop_it(self):
        booking, rid = self.ready("rebook")
        self.booking(start=datetime.now(UTC).replace(microsecond=0) + timedelta(days=10), status="cancelled")
        self.assertEqual(self.send().outcome, "sent")

    def test_an_inactive_service_or_a_removed_interval_stops_it(self):
        booking, rid = self.ready("rebook")
        with superuser() as cur:
            cur.execute("update public.booking_services set is_active = false where id = %s", (self.sid,))
        self.assertEqual(self.send().reason, "service_inactive")
        self.assertEqual(self.state(rid)[:2], ("stopped", "service_inactive"))
        booking2, rid2 = self.ready("rebook", interval=None, start=self.past - timedelta(days=4))
        with superuser() as cur:
            cur.execute("update public.booking_services set is_active = true, attributes = '{}' "
                        "where id = %s", (self.sid,))
        self.assertEqual(self.send().reason, "no_rebook_interval")
        self.assertEqual(self.state(rid2)[:2], ("stopped", "no_rebook_interval"))
        self.assertEqual(self.sent, [])

    def test_of_two_pending_rebooks_only_the_latest_bookings_goes_out(self):
        first, first_rid = self.ready("rebook", start=self.past - timedelta(days=30))
        second = self.booking(start=self.past - timedelta(days=20), status="completed")
        second_rid = self.row(second, "rebook")
        # the earlier booking's reminder stops itself (a later booking exists)
        self.assertEqual(self.send().reason, "already_rebooked")
        self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state(first_rid)[:2], ("stopped", "already_rebooked"))
        self.assertEqual(self.state(second_rid)[0], "sent")
        self.assertEqual(self.send().outcome, "idle")

    def test_at_most_one_rebook_per_customer_per_service_per_interval(self):
        """A rebook for the same customer and service was already sent inside the interval."""
        booking, rid = self.ready("rebook", start=self.past - timedelta(days=10))
        earlier = self.booking(start=self.past - timedelta(days=40), status="completed")
        earlier_rid = self.row(earlier, "rebook")
        with superuser() as cur:
            cur.execute("update public.booking_reminders set status = 'sent', "
                        "settled_at = now() - interval '1 day' where id = %s", (earlier_rid,))
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("stopped", "interval_cap"))
        self.assertEqual(self.state(rid)[:2], ("stopped", "interval_cap"))
        self.assertEqual(self.sent, [])

    def test_the_cap_lets_a_new_interval_through(self):
        booking, rid = self.ready("rebook", start=self.past - timedelta(days=10))
        earlier = self.booking(start=self.past - timedelta(days=90), status="completed")
        earlier_rid = self.row(earlier, "rebook")
        with superuser() as cur:       # sent 40 days ago: outside the 28-day interval
            cur.execute("update public.booking_reminders set status = 'sent', "
                        "settled_at = now() - interval '40 days' where id = %s", (earlier_rid,))
        self.assertEqual(self.send().outcome, "sent")

    def test_the_cap_is_per_customer_and_per_service(self):
        booking, rid = self.ready("rebook", start=self.past - timedelta(days=10))
        other_service = self.call(b.create_service, name="Braids", duration_minutes=60)
        with superuser() as cur:
            cur.execute("insert into public.bookings (tenant_id, reference, customer_id, service_id, "
                        "staff_id, start_at, end_at, blocked_until, status, source, service_name, "
                        "duration_minutes, idempotency_key) values (%s, 'BK-CAPSVC', %s, %s, %s, %s, %s, %s, "
                        "'completed', 'dashboard', 'Braids', 60, %s) returning id",
                        (self.TENANT, self.cust, str(other_service["id"]), self.s1,
                         self.past - timedelta(days=40), self.past - timedelta(days=40, hours=-1),
                         self.past - timedelta(days=40, hours=-1), f"k-{uuid.uuid4()}"))
            other = cur.fetchone()[0]
            cur.execute("insert into public.booking_reminders (tenant_id, booking_id, kind, customer_id, "
                        "anchor_start_at, due_at, status, settled_at) select %s, id, 'rebook', customer_id, "
                        "start_at, now(), 'sent', now() - interval '1 day' from public.bookings "
                        "where id = %s", (self.TENANT, other))
        self.assertEqual(self.send().outcome, "sent")        # a different service's rebook never counts


class SenderIsolationTests(PostVisitSenderCase):
    def test_another_tenants_pump_never_sends_this_tenants_rows(self):
        booking, rid = self.ready("followup")
        result = sender.send_next(self.settings, TENANT_TWO_ID, send_text=None, send_template=None,
                                  send_buttons=None, dispatch=None)
        self.assertEqual(result.outcome, "idle")
        self.assertEqual(self.state(rid)[0], "scheduled")
        self.assertEqual(self.sent, [])


# ======================================================================================= dashboard
class DashboardTests(DashboardCase):
    def automations_page(self):
        return self.html(self.client.get(f"/t/{T1}/automations"))

    def test_the_automations_page_shows_both_kinds_off_by_default(self):
        page = self.automations_page()
        for text in ("Post-appointment follow-ups", "Rebooking reminders", "marketing messages",
                     "3 hours after a booking is marked completed"):
            self.assertIn(text, page)
        self.assertEqual(self.rows("select count(*) from public.messaging_automations where tenant_id = %s "
                                   "and kind in ('booking_followup', 'booking_rebook')", (T1,)), [(0,)])
        self.set_model("products")
        self.assertNotIn("Rebooking reminders", self.automations_page())

    def test_the_owner_switches_each_one_on_and_the_followup_delay_shows(self):
        from tests.test_booking_reminders import consent_csrf  # noqa: PLC0415

        for kind in ("booking_followup", "booking_rebook"):
            response = self.client.post(f"/t/{T1}/automations/{kind}/settings",
                                        data={"csrf_token": consent_csrf(), "enabled": "1"})
            self.assertEqual(response.status_code, 302)
        self.assertEqual(sorted(self.rows("select kind from public.messaging_automations where tenant_id = %s "
                                          "and enabled and kind in ('booking_followup', 'booking_rebook')",
                                          (T1,))),
                         [("booking_followup",), ("booking_rebook",)])
        self.set_config(enabled=True, followup_after_hours=6)
        self.assertIn("6 hours after a booking is marked completed", self.automations_page())

    def test_the_booking_detail_shows_both_kinds_with_state_and_reason(self):
        with superuser() as cur:
            for kind in ("booking_followup", "booking_rebook"):
                cur.execute("insert into public.messaging_automations (tenant_id, kind, enabled) "
                            "values (%s, %s, true)", (T1, kind))
        with superuser() as cur:
            cur.execute("update public.booking_services set attributes = %s where id = %s",
                        (json.dumps({"rebook_after_days": 28}), self.sid))
        booking = self.book(at(MON8, 10))
        self.call(b.set_status, str(booking["id"]), "completed", OWNER, now=at(MON8, 11))
        page = self.html(self.get(f"/{booking['id']}"))
        self.assertIn("Post-appointment follow-up", page)
        self.assertIn("Rebooking reminder", page)
        self.call(b.set_status, str(booking["id"]), "no_show", OWNER, now=at(MON8, 12))
        page = self.html(self.get(f"/{booking['id']}"))
        self.assertIn("The booking was corrected after it was completed", page)
        automations = self.automations_page()
        self.assertIn("Post-appointment follow-up", automations)
        self.assertIn("The booking was corrected after it was completed", automations)

    def test_the_owner_sets_clears_and_validates_the_rebook_interval_on_the_services_page(self):
        service = self.sid
        base = {"name": "Haircut", "duration_minutes": "60", "buffer_after_minutes": "0",
                "price": "", "min_notice_minutes": "", "max_advance_days": "", "category": "",
                "description": ""}
        page = self.html(self.get(f"/services/{service}"))
        self.assertIn('name="rebook_after_days"', page)
        with superuser() as cur:
            cur.execute("update public.booking_services set attributes = %s where id = %s",
                        (json.dumps({"keep": "me"}), service))
        self.assertEqual(self.post(f"/services/{service}", **base, rebook_after_days="28").status_code, 302)
        attributes = self.rows("select attributes from public.booking_services where id = %s", (service,))[0][0]
        self.assertEqual(attributes, {"keep": "me", "rebook_after_days": 28})
        self.assertIn('value="28"', self.html(self.get(f"/services/{service}")))
        for bad in ("6", "366", "abc", "2.5"):
            with self.subTest(bad=bad):
                response = self.post(f"/services/{service}", **base, rebook_after_days=bad)
                self.assertEqual(response.status_code, 400, bad)
        self.assertEqual(self.rows("select attributes->>'rebook_after_days' from public.booking_services "
                                   "where id = %s", (service,)), [("28",)])
        # a form without the field (an older client) leaves it alone; a blank one clears it
        self.assertEqual(self.post(f"/services/{service}", **base).status_code, 302)
        self.assertEqual(self.rows("select attributes->>'rebook_after_days' from public.booking_services "
                                   "where id = %s", (service,)), [("28",)])
        self.assertEqual(self.post(f"/services/{service}", **base, rebook_after_days="").status_code, 302)
        self.assertEqual(self.rows("select attributes from public.booking_services where id = %s",
                                   (service,))[0][0], {"keep": "me"})
        # a new service can be created with an interval
        created = self.create_service(rebook_after_days="14")
        self.assertEqual(self.rows("select attributes from public.booking_services where id = %s",
                                   (created,))[0][0], {"rebook_after_days": 14})

    def test_staff_cannot_change_the_interval(self):
        self.login(TENANT_ONE_STAFF_USER_ID)
        page = self.html(self.get(f"/services/{self.sid}"))
        self.assertRegex(page, r'<fieldset class="plain" disabled>')
        response = self.post(f"/services/{self.sid}", name="Haircut", duration_minutes="60",
                             buffer_after_minutes="0", rebook_after_days="30")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.rows("select attributes from public.booking_services where id = %s",
                                   (self.sid,))[0][0], {})

    def test_the_settings_page_saves_the_followup_delay(self):
        form = {"slot_granularity_minutes": "15", "min_notice_minutes": "60", "max_advance_days": "60",
                "cancellation_cutoff_hours": "2", "approval": "auto",
                "send_window_start": "08:00", "send_window_end": "20:30"}
        self.assertIn('name="followup_after_hours"', self.html(self.get("/settings")))
        response = self.post("/settings", **form, followup_after_hours="12")
        self.assertEqual(response.status_code, 302, self.html(response)[:300])
        self.assertEqual(self.config()["bookings"]["followup_after_hours"], 12)
        for bad in ("0", "73", "abc"):
            with self.subTest(bad=bad):
                self.assertEqual(self.post("/settings", **form, followup_after_hours=bad).status_code, 400)
        self.assertEqual(self.config()["bookings"]["followup_after_hours"], 12)
        self.post("/settings", **form)                    # blank / absent leaves it
        self.assertEqual(self.config()["bookings"]["followup_after_hours"], 12)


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
