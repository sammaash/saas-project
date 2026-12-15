"""Bookings Phase 5a: the owner's Insights page (/bookings/analytics).

Every metric is proven on a small, known, fictional data set (names, +2547000000xx numbers,
service names). Runs against the local PostgreSQL test database as the real ``app_backend`` role,
so tenant isolation is exercised by RLS, not by mocks. Nothing here may send a message.
"""

from __future__ import annotations

import random
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone

from platform_admin.services import booking_insights as insights
from saas import bookings as b
from tests.saas_test_support import (
    TENANT_ONE_STAFF_USER_ID,
    TENANT_TWO_OWNER_USER_ID,
)
from tests.test_bookings_dashboard import T1, T2
from tests.test_bookings_db import MON8, at, superuser
from tests.test_bookings_workspace import WorkspaceCase

UTC = timezone.utc
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ"
FIRST, LAST = date(2027, 3, 8), date(2027, 3, 14)          # Monday to Sunday
RANGE = {"range": "custom", "from": "2027-03-08", "to": "2027-03-14"}


class InsightsCase(WorkspaceCase):
    """Tenant one: Sam (s1) and Tina (s2) work Mon-Fri 09:00-17:00 (Nairobi, UTC+3)."""

    def ins(self, start, minutes=60, *, staff="s1", status="confirmed", source="dashboard",
            service="Haircut", created=None, tenant=T1, customer=None, service_id=None,
            staff_id=None):
        """A booking row with a chosen status, source and creation time (lead time)."""
        created = created or start - timedelta(hours=1)
        end = start + timedelta(minutes=minutes)
        with superuser() as cur:
            cur.execute(
                "insert into public.bookings (tenant_id, reference, customer_id, service_id, "
                "staff_id, start_at, end_at, buffer_after_minutes, blocked_until, status, source, "
                "is_walk_in, service_name, duration_minutes, idempotency_key, created_at, cancelled_at) "
                "values (%s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
                (tenant, "BK-" + "".join(random.choice(ALPHABET) for _ in range(6)), customer or self.customer,
                 service_id or self.sid, staff_id or {"s1": self.s1, "s2": self.s2}[staff], start,
                 end, end, status, source, source == "walk_in", service, minutes, f"ins-{uuid.uuid4()}", created,
                 created if status == "cancelled" else None))
            return str(cur.fetchone()[0])

    def reminder(self, booking_id, status, kind="confirmation", tenant=T1):
        with superuser() as cur:
            cur.execute("select start_at, customer_id from public.bookings where id = %s",
                        (booking_id,))
            start, customer = cur.fetchone()
            cur.execute(
                "insert into public.booking_reminders (tenant_id, booking_id, kind, customer_id, "
                "anchor_start_at, due_at, status, reason) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                (tenant, booking_id, kind, customer, start, start - timedelta(hours=1), status,
                 "test" if status in ("skipped", "stopped") else None))

    def time_off(self, staff, start, end):
        with superuser() as cur:
            cur.execute("insert into public.booking_time_off (tenant_id, staff_id, start_at, "
                        "end_at, kind) values (%s, %s, %s, %s, 'leave')",
                        (T1, {"s1": self.s1, "s2": self.s2, None: None}[staff], start, end))

    def result(self, first=FIRST, last=LAST, tenant=T1):
        return insights.insights(self.settings, tenant, first, last)

    def seed_week(self):
        """The known week used by the metric tests (all times Nairobi local)."""
        self.set_model("services")
        # Sam: leave all day Wednesday. Everyone: closed Friday afternoon (tenant-wide).
        colour = str(self.call(b.create_service, name="Colour", duration_minutes=30)["id"])
        self.time_off("s1", at(10, 0), at(11, 0))
        self.time_off(None, at(12, 13), at(12, 17))
        ids = {}
        ids["a"] = self.ins(at(8, 9), 60, staff="s1", status="confirmed", source="whatsapp_ai",
                            created=at(6, 9))                              # lead 48 h
        ids["b"] = self.ins(at(8, 10), 60, staff="s1", status="completed", source="dashboard",
                            created=at(8, 8))                              # lead 2 h
        ids["c"] = self.ins(at(9, 10), 90, staff="s1", status="no_show", source="phone",
                            created=at(9, 9))                              # lead 1 h
        ids["d"] = self.ins(at(8, 14), 60, staff="s2", status="cancelled", source="whatsapp_ai",
                            created=at(7, 14))
        ids["e"] = self.ins(at(9, 10), 60, staff="s2", status="completed", source="walk_in",
                            created=at(9, 10))                             # lead 0
        ids["f"] = self.ins(at(11, 15), 30, staff="s2", status="pending", source="dashboard",
                            service="Colour", service_id=colour, created=at(11, 13))          # lead 2 h
        ids["g"] = self.ins(at(11, 10), 60, staff="s1", status="confirmed", source="whatsapp_ai",
                            created=at(9, 10))                             # lead 48 h
        self.ins(at(15, 10), 60, staff="s1", status="completed")           # after the range
        self.ins(at(5, 10), 60, staff="s1", status="completed")            # before the range
        # Customer messages: 2 sent, 1 failed, 1 unknown; scheduled / skipped are not counted.
        self.reminder(ids["a"], "sent")
        self.reminder(ids["a"], "sent", "reminder_24h")
        self.reminder(ids["b"], "failed")
        self.reminder(ids["c"], "unknown")
        self.reminder(ids["f"], "scheduled", "reminder_2h")
        self.reminder(ids["g"], "skipped", "reminder_2h")
        outside = self.ins(at(15, 11), 60, staff="s1")
        self.reminder(outside, "sent")
        return ids


# ===========================================================================================
class MetricTests(InsightsCase):
    def setUp(self):
        super().setUp()
        self.ids = self.seed_week()
        self.data = self.result()

    def test_counts_created_completed_cancelled_and_no_show_rate(self):
        d = self.data
        self.assertEqual((d["total"], d["completed"], d["cancelled"], d["no_show"]), (7, 2, 1, 1))
        # "Created" is by creation time, not start: a (made on the 6th, starts on the 8th) is not
        # created on the 8th, and the out-of-range bookings are created out of range too.
        self.assertEqual(d["created"], 5)
        self.assertEqual(self.result(date(2027, 3, 8), date(2027, 3, 8))["created"], 1)
        # Created inside the range but starting after it: counted as created, not as started.
        self.ins(at(25, 10), 60, staff="s1", created=at(9, 11))
        later = self.result()
        self.assertEqual((later["created"], later["total"]), (6, 7))
        self.assertEqual(d["outcomes"], 3)
        self.assertEqual(d["no_show_rate"], 33.3)            # 1 of (2 completed + 1 no-show)

    def test_utilisation_removes_time_off_closures_and_ignores_days_without_hours(self):
        by_name = {s["name"]: s for s in self.data["staff"]}
        # Sam: 5 days x 480 min - Wednesday leave 480 - Friday closure 240 = 1680 available.
        self.assertEqual(by_name["Sam"]["available"], 1680)
        self.assertEqual(by_name["Sam"]["booked"], 60 + 60 + 90 + 60)       # cancelled excluded
        self.assertEqual(by_name["Sam"]["percent"], 16)                     # 270 / 1680
        # Tina: 5 x 480 - Friday closure 240 = 2160; booked 60 + 30 (her cancelled one excluded).
        self.assertEqual(by_name["Tina"]["available"], 2160)
        self.assertEqual(by_name["Tina"]["booked"], 90)
        self.assertEqual(by_name["Tina"]["percent"], 4)

    def test_a_specialist_with_no_hours_has_no_utilisation_figure_not_a_division_by_zero(self):
        uma = self.call(b.create_staff, display_name="Uma", sort_order=3)
        row = {s["name"]: s for s in self.result()["staff"]}["Uma"]
        self.assertEqual((row["available"], row["booked"], row["percent"]), (0, 0, None))
        self.ins(at(9, 12), 45, staff_id=str(uma["id"]))
        row = {s["name"]: s for s in self.result()["staff"]}["Uma"]
        self.assertEqual((row["available"], row["booked"], row["percent"]), (0, 45, None))

    def test_a_deactivated_specialist_with_nothing_in_the_range_is_left_out(self):
        gone = self.call(b.create_staff, display_name="Gone", sort_order=4)
        self.call(b.set_staff_active, str(gone["id"]), False)
        self.assertNotIn("Gone", [s["name"] for s in self.result()["staff"]])

    def test_top_services_count_non_cancelled_bookings(self):
        self.assertEqual([(s["name"], s["count"]) for s in self.data["services"]],
                         [("Haircut", 5), ("Colour", 1)])
        self.assertEqual(self.data["services"][0]["width"], 100)

    def test_busiest_hours_use_the_business_timezone_and_fill_the_gaps(self):
        counts = {h["hour"]: h["count"] for h in self.data["hours"]}
        # 09:00 x1, 10:00 x4 (b, c, e, g), 15:00 x1; the cancelled 14:00 booking is not counted.
        self.assertEqual(counts, {9: 1, 10: 4, 11: 0, 12: 0, 13: 0, 14: 0, 15: 1})
        widths = {h["hour"]: h["width"] for h in self.data["hours"]}
        self.assertEqual((widths[10], widths[9], widths[11]), (100, 25, 0))

    def test_average_lead_time_is_booked_to_start_for_non_cancelled_bookings(self):
        # (48 h + 2 h + 1 h + 0 + 2 h + 48 h) / 6 = 16 h 50 min
        self.assertEqual(self.data["lead_label"], "16 h 50 min")
        self.assertEqual(insights.lead_label(90 * 60), "1 h 30 min")
        self.assertEqual(insights.lead_label(3 * 86400), "3 d")
        self.assertEqual(insights.lead_label(40 * 60), "40 min")
        self.assertEqual(insights.lead_label(None), "")

    def test_source_split_is_whatsapp_versus_manual(self):
        rows = {s["label"]: s["count"] for s in self.data["sources"]}
        self.assertEqual(rows, {"WhatsApp assistant": 3,
                                "Entered by the team (dashboard, phone, walk-in)": 4})
        self.assertEqual([s["percent"] for s in self.data["sources"]], [43, 57])

    def test_an_api_source_gets_its_own_row_only_when_there_is_one(self):
        self.ins(at(9, 11), 30, staff="s2", source="api")
        rows = {s["label"]: s["count"] for s in self.result()["sources"]}
        self.assertEqual(rows["Other (API)"], 1)

    def test_reminder_delivery_counts_sent_failed_and_unknown_for_bookings_in_the_range(self):
        self.assertEqual(self.data["reminders"], {"sent": 2, "failed": 1, "unknown": 1, "total": 4})

    def test_nothing_is_sent_or_written_by_looking_at_the_numbers(self):
        before = self.rows("select count(*) from public.bookings", ())[0][0]
        self.login_owner()
        self.assertEqual(self.client.get(f"/t/{T1}/bookings/analytics", query_string=RANGE)
                         .status_code, 200)
        self.assertEqual(self.rows("select count(*) from public.bookings", ())[0][0], before)
        self.assertEqual(self.rows("select count(*) from public.booking_reminders "
                                   "where status = 'sending'", ())[0][0], 0)
        for mock in self.send_mocks:
            mock.assert_not_called()

    def login_owner(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.login(TENANT_ONE_OWNER_USER_ID)


# ===========================================================================================
class EmptyAndRangeTests(InsightsCase):
    def test_an_empty_range_is_all_zeroes_and_empty_states_not_errors(self):
        data = self.result(date(2027, 6, 1), date(2027, 6, 7))
        self.assertEqual((data["total"], data["completed"], data["cancelled"]), (0, 0, 0))
        self.assertIsNone(data["no_show_rate"])
        self.assertEqual((data["services"], data["hours"], data["lead_label"]), ([], [], ""))
        self.assertEqual(data["reminders"]["total"], 0)
        self.assertTrue(all(s["booked"] == 0 for s in data["staff"]))

    def test_the_page_shows_clear_empty_states(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.login(TENANT_ONE_OWNER_USER_ID)
        response = self.client.get(f"/t/{T1}/bookings/analytics", query_string={
            "range": "custom", "from": "2027-06-01", "to": "2027-06-07"})
        self.assertEqual(response.status_code, 200)
        page = self.html(response)
        for text in ("No bookings in this period", "No finished bookings yet",
                     "No bookings to rank yet", "No bookings to show yet",
                     "No customer messages were sent"):
            self.assertIn(text, page)
        self.assertNotIn("Traceback", page)

    def test_days_follow_the_business_timezone_not_utc(self):
        # 22:30 UTC on the 8th is 01:30 on the 9th in Nairobi.
        self.ins(datetime(2027, 3, 8, 22, 30, tzinfo=UTC), 30)
        self.assertEqual(self.result(date(2027, 3, 8), date(2027, 3, 8))["total"], 0)
        self.assertEqual(self.result(date(2027, 3, 9), date(2027, 3, 9))["total"], 1)
        # Local midnight is the boundary: 00:00 on the 10th belongs to the 10th, 23:30 on the 9th not.
        self.ins(at(10, 0), 30, staff="s2")
        self.assertEqual(self.result(date(2027, 3, 9), date(2027, 3, 9))["total"], 1)
        self.assertEqual(self.result(date(2027, 3, 10), date(2027, 3, 10))["total"], 1)
        self.set_config(timezone_name="Pacific/Auckland")
        self.assertEqual(self.result(date(2027, 3, 8), date(2027, 3, 8))["total"], 0)

    def test_preset_ranges_are_in_the_tenant_timezone(self):
        today = date(2027, 3, 1)
        self.assertEqual((insights.resolve_range({"range": "today"}, today)["first"],
                          insights.resolve_range({"range": "today"}, today)["last"]), (today, today))
        seven = insights.resolve_range({"range": "7d"}, today)
        self.assertEqual((seven["first"], seven["last"], seven["days"]),
                         (date(2027, 2, 23), today, 7))
        thirty = insights.resolve_range({"range": "30d"}, today)
        self.assertEqual((thirty["first"], thirty["days"]), (date(2027, 1, 31), 30))
        self.assertEqual(insights.resolve_range({}, today)["key"], "30d")          # default
        self.assertEqual(insights.resolve_range({"range": "bogus"}, today)["key"], "30d")

    def test_presets_on_the_page_use_the_fixed_clock(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.login(TENANT_ONE_OWNER_USER_ID)
        self.ins(datetime(2027, 3, 1, 7, 0, tzinfo=UTC), 30)           # today, 10:00 Nairobi
        self.ins(datetime(2027, 2, 24, 7, 0, tzinfo=UTC), 30, staff="s2")      # within 7 days
        self.ins(datetime(2027, 2, 20, 7, 0, tzinfo=UTC), 30)          # within 30 days only
        self.ins(datetime(2027, 1, 20, 7, 0, tzinfo=UTC), 30, staff="s2")      # older than 30 days

        def total(preset):
            page = self.html(self.client.get(f"/t/{T1}/bookings/analytics",
                                             query_string={"range": preset}))
            return int(re.search(r"<dt>Created</dt><dd>(\d+)</dd>", page).group(1))

        self.assertEqual([total("today"), total("7d"), total("30d")], [1, 2, 3])
        self.assertEqual(total(""), 3)                                           # default is 30 days

    def test_custom_range_limits(self):
        today = date(2027, 3, 1)
        ok = insights.resolve_range({"range": "custom", "from": "2026-03-02", "to": "2027-03-02"},
                                    today)
        self.assertIsNone(ok["error"])
        self.assertEqual(ok["days"], 366)
        for args in ({"range": "custom", "from": "2026-03-01", "to": "2027-03-02"},   # 367 days
                     {"range": "custom", "from": "2027-03-05", "to": "2027-03-01"},   # reversed
                     {"range": "custom", "from": "2027-03-05"},                      # no end
                     {"range": "custom", "from": "junk", "to": "2027-03-01"}):
            with self.subTest(args=args):
                self.assertIsNotNone(insights.resolve_range(args, today)["error"])

    def test_a_bad_custom_range_is_a_400_with_a_message_and_no_numbers(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.login(TENANT_ONE_OWNER_USER_ID)
        response = self.client.get(f"/t/{T1}/bookings/analytics", query_string={
            "range": "custom", "from": "2025-01-01", "to": "2027-01-01"})
        self.assertEqual(response.status_code, 400)
        page = self.html(response)
        self.assertIn("at most 366 days", page)
        self.assertNotIn("insights-bookings", page)


# ===========================================================================================
class AccessAndPrivacyTests(InsightsCase):
    PATH = f"/t/{T1}/bookings/analytics"

    def test_owner_sees_the_page_with_the_insights_tab(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.login(TENANT_ONE_OWNER_USER_ID)
        page = self.html(self.client.get(self.PATH))
        self.assertIn(">Insights<", page)
        self.assertIn('class="subnav"', page)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", page))
        self.assertIsNone(re.search(r"\sstyle=|\sonclick=", page))

    def test_staff_get_403_and_no_tab(self):
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.client.get(self.PATH).status_code, 403)
        # (The business Overview is also called "Insights" in the More menu since T1024, so check
        # the bookings analytics tab by its link.)
        self.assertNotIn(f'href="/t/{T1}/bookings/analytics"', self.html(self.client.get(f"/t/{T1}/bookings")))

    def test_staff_get_403_even_when_the_own_calendar_rule_is_on(self):
        self.set_config(enabled=True, staff_see_own_only=True)
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.client.get(self.PATH).status_code, 403)

    def test_strangers_get_403(self):
        from tests.saas_test_support import OUTSIDER_USER_ID
        self.login(OUTSIDER_USER_ID)
        self.assertEqual(self.client.get(self.PATH).status_code, 403)

    def test_a_404_when_bookings_are_off_for_owner_and_staff(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        for setup in (lambda: self.set_model("products"),
                      lambda: (self.set_model("products"), self.set_config(enabled=False))):
            setup()
            for user in (TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID):
                self.login(user)
                self.assertEqual(self.client.get(self.PATH).status_code, 404)

    def test_an_empty_state_not_a_404_when_a_services_business_has_bookings_off(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.set_model("services")
        self.set_config(enabled=False)
        self.login(TENANT_ONE_OWNER_USER_ID)
        response = self.client.get(self.PATH)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Bookings are off", self.html(response))

    def test_the_page_has_numbers_only_no_customer_names_numbers_or_references(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.login(TENANT_ONE_OWNER_USER_ID)
        named = self.new_customer("Zuri Privacy Test")
        with superuser() as cur:
            cur.execute("select wa_id from public.customers where id = %s", (named,))
            wa_id = cur.fetchone()[0]
        booking = self.ins(at(8, 10), customer=named, status="completed")
        reference = self.rows("select reference from public.bookings where id = %s", (booking,))[0][0]
        page = self.html(self.client.get(self.PATH, query_string=RANGE))
        self.assertIn("<dt>Created</dt><dd>1</dd>", page)
        for secret in ("Zuri", "Privacy", "Amina", wa_id, reference, "+2547"):
            self.assertNotIn(secret, page)


# ===========================================================================================
class IsolationTests(InsightsCase):
    """Two businesses with bookings: each Insights page shows only its own numbers."""

    def setUp(self):
        super().setUp()
        self.set_model("services")
        self.set_model("services", tenant=T2)
        self.set_config(tenant=T2, enabled=True)
        service = self.call(b.create_service, tenant=T2, name="Foreign cut", duration_minutes=30)
        staff = self.call(b.create_staff, tenant=T2, display_name="Foreign Sam")
        self.call(b.assign_staff_to_service, str(service["id"]), str(staff["id"]), tenant=T2)
        self.call(b.replace_schedule, str(staff["id"]), None, [
            {"weekday": 1, "start_time": time(9), "end_time": time(17)}], tenant=T2)
        customer = self.t2_customer = self.new_customer("Zuri Foreign", tenant=T2)
        # Tenant one: 2 bookings. Tenant two: 3 bookings (same dates), different service.
        self.ins(at(8, 10), 60, status="completed")
        self.ins(at(8, 12), 60, status="completed", staff="s2")
        for hour in (10, 11, 12):
            self.ins(at(8, hour), 30, tenant=T2, customer=customer, service="Foreign cut",
                     service_id=str(service["id"]), staff_id=str(staff["id"]), status="no_show",
                     source="whatsapp_ai")
        self.theirs = {"service": str(service["id"]), "staff": str(staff["id"])}

    def test_each_service_result_counts_only_its_own_tenant(self):
        mine, theirs = self.result(tenant=T1), self.result(tenant=T2)
        self.assertEqual((mine["total"], mine["completed"], mine["no_show"]), (2, 2, 0))
        self.assertEqual((theirs["total"], theirs["completed"], theirs["no_show"]), (3, 0, 3))
        self.assertEqual([s["name"] for s in mine["services"]], ["Haircut"])
        self.assertEqual([s["name"] for s in theirs["services"]], ["Foreign cut"])
        self.assertEqual({s["name"] for s in mine["staff"]}, {"Sam", "Tina"})
        self.assertEqual({s["name"] for s in theirs["staff"]}, {"Foreign Sam"})

    def test_each_page_shows_only_its_own_business(self):
        from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID
        self.login(TENANT_ONE_OWNER_USER_ID)
        mine = self.html(self.client.get(f"/t/{T1}/bookings/analytics", query_string=RANGE))
        self.assertIn("<dt>Created</dt><dd>2</dd>", mine)
        self.assertIn("Haircut", mine)
        self.assertNotIn("Foreign", mine)
        self.login(TENANT_TWO_OWNER_USER_ID)
        theirs = self.html(self.client.get(f"/t/{T2}/bookings/analytics", query_string=RANGE))
        self.assertIn("<dt>Created</dt><dd>3</dd>", theirs)
        self.assertIn("Foreign cut", theirs)
        self.assertNotIn("Haircut", theirs)
        self.assertNotIn("Sam</td>", theirs.replace("Foreign Sam", ""))

    def test_reminders_are_counted_per_tenant(self):
        booking = self.ins(at(8, 13), 30, tenant=T2, customer=self.t2_customer,
                           service_id=self.theirs["service"],
                           staff_id=self.theirs["staff"], service="Foreign cut")
        self.reminder(booking, "sent", tenant=T2)
        self.assertEqual(self.result(tenant=T1)["reminders"]["total"], 0)
        self.assertEqual(self.result(tenant=T2)["reminders"]["sent"], 1)

    def test_one_owner_cannot_open_the_other_businesss_insights(self):
        self.login(TENANT_TWO_OWNER_USER_ID)
        self.assertEqual(self.client.get(f"/t/{T1}/bookings/analytics").status_code, 403)

    def test_every_insights_query_carries_both_tenant_predicates(self):
        with open(insights.__file__, encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn('_SCOPE = "tenant_id = app.current_tenant_id() and tenant_id = %s"', source)
        # Every statement that reads a booking table uses the shared scope (or the explicit
        # two-part predicate on the reminder join) within the same statement.
        for table in ("public.bookings", "public.booking_staff", "public.booking_time_off",
                      "public.booking_working_hours", "public.booking_reminders"):
            for match in re.finditer(re.escape(table), source):
                window = source[match.start(): match.start() + 500]
                self.assertTrue(
                    "{_SCOPE}" in window or "{in_range}" in window
                    or ("r.tenant_id = app.current_tenant_id() and r.tenant_id = %s" in window),
                    f"{table} read without both tenant predicates")
