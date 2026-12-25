"""Bookings Phase 2b: Calendar, List, Booking detail, New booking / walk-in and the cards on the
customer, overview and inbox pages, through the real Flask routes, services, RLS and triggers.

Same fixtures as the Phase 2a tests (tenant one, bookings on, model ``services``, two specialists,
weekday hours 09:00-17:00). Everything is fictional (names, +2547000000xx numbers) and the tests
assert that nothing is ever sent to a customer.
"""

from __future__ import annotations

import random
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from platform_admin.routes import tenant_dashboard
from platform_admin.services import bookings as bookings_service
from saas import bookings as b
from tests.saas_test_support import (
    TENANT_ONE_CHANNEL_ID,
    TENANT_ONE_OWNER_USER_ID,
    TENANT_ONE_STAFF_USER_ID,
    OUTSIDER_USER_ID,
    TENANT_TWO_OWNER_USER_ID,
)
from tests.test_bookings_dashboard import CSRF, T1, T2, DashboardCase
from tests.test_bookings_db import MON8, NOW, OWNER, SECRET, STAFF_ACTOR, at, superuser

UTC = timezone.utc
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ"


class WorkspaceCase(DashboardCase):
    def setUp(self):
        # Registered first, so it runs last: the bookings are wiped before their contacts.
        self.addCleanup(self._cleanup_contacts)
        super().setUp()
        self.now = NOW                                   # Monday 2027-03-01 09:00 Nairobi
        clock = patch.object(tenant_dashboard, "_utcnow", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def _cleanup_contacts(self):
        with superuser() as cur:
            cur.execute("delete from public.customers where wa_id like 'phone:+2547000000%%' "
                        "or wa_id like 'walkin:%%' or wa_id like '2547000000%%'")

    # -- helpers -----------------------------------------------------------------------
    def raw_booking(self, start, minutes=60, staff=None, status="confirmed", customer=None,
                    source="dashboard", conversation=None, tenant=None):
        tenant = tenant or T1
        staff = staff or self.s1
        reference = "BK-" + "".join(random.choice(ALPHABET) for _ in range(6))
        with superuser() as cur:
            cur.execute(
                "insert into public.bookings (tenant_id, reference, customer_id, conversation_id, "
                "service_id, staff_id, start_at, end_at, buffer_after_minutes, blocked_until, "
                "status, source, service_name, duration_minutes, idempotency_key) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s, 'Haircut', %s, %s) "
                "returning id", (tenant, reference, customer or self.customer, conversation,
                                 self.sid, staff, start, start + timedelta(minutes=minutes),
                                 start + timedelta(minutes=minutes), status, source, minutes,
                                 f"raw-{uuid.uuid4()}"))
            return str(cur.fetchone()[0])

    def conversation_for(self, customer):
        with superuser() as cur:
            cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id) "
                        "values (%s, %s, %s) returning id", (T1, customer, TENANT_ONE_CHANNEL_ID))
            return str(cur.fetchone()[0])

    def bookings_count(self):
        return self.rows("select count(*) from public.bookings where tenant_id = %s", (T1,))[0][0]

    def slot_values(self, page):
        return re.findall(r'name="slot" value="([^"]+)"', page)

    def customer_ids(self, tenant=T1):
        return {r[0] for r in self.rows("select id::text from public.customers where tenant_id = %s",
                                        (tenant,))}

    def new_form(self, slot=None, **override):
        form = {"service_id": self.sid, "staff_id": self.s1, "date": f"2027-03-{MON8:02d}",
                "customer_id": self.customer, "form_token": f"token-{uuid.uuid4().hex}",
                "notes": "", "source": "dashboard", **override}
        if slot is not None:
            form["slot"] = f"{slot.isoformat()}|{form['staff_id'] or ''}"
        return form


# ===========================================================================================
class CalendarTests(WorkspaceCase):
    def test_day_view_shows_bookings_time_off_and_closures_in_the_tenant_timezone(self):
        self.book(at(MON8, 10), staff="s1")
        self.call(b.add_time_off, staff_id=self.s2, start_at=at(MON8, 12), end_at=at(MON8, 13),
                  kind="leave")
        self.call(b.add_time_off, staff_id=None, start_at=at(MON8, 15), end_at=at(MON8, 16),
                  reason="Staff meeting")
        page = self.html(self.get(f"?date=2027-03-{MON8:02d}"))
        self.assertIn('class="cal-grid', page)
        self.assertIn("<table", page)
        self.assertIn("10:00–11:00", page)           # Nairobi wall clock, not the stored UTC 07:00
        self.assertNotIn("07:00–08:00", page)
        self.assertIn("Amina", page)                  # first name only
        self.assertNotIn("Amina Test", page.split('class="cal-agenda"')[0])
        self.assertIn("Haircut", page)
        self.assertIn(">Confirmed<", page)            # status is text, not colour alone
        self.assertIn("Leave", page)
        self.assertIn("Closed", page)
        self.assertIn("Staff meeting", page)
        self.assertIn("cal-off-block", page)
        self.assertIn("Sam", page)
        self.assertIn("Tina", page)
        self.assertIn("Africa/Nairobi", page)
        self.assertIn("Calendar</a>", page)
        self.assertIn(">List<", page)

    def test_the_block_links_to_the_booking_detail(self):
        booking = self.book(at(MON8, 10))
        page = self.html(self.get(f"?date=2027-03-{MON8:02d}"))
        self.assertIn(f'href="/t/{T1}/bookings/{booking["id"]}"', page)

    def test_week_view_is_one_specialist_with_a_column_per_day(self):
        self.book(at(MON8, 10), staff="s1")
        self.book(at(MON8 + 2, 14), staff="s1", customer=self.customer2)
        self.book(at(MON8 + 1, 11), staff="s2")
        page = self.html(self.get(f"?view=week&date=2027-03-{MON8 + 3:02d}&staff={self.s1}"))
        for label in ("Mon 08 Mar", "Tue 09 Mar", "Wed 10 Mar", "Sun 14 Mar"):
            self.assertIn(label, page)
        self.assertIn("cal-week", page)
        self.assertIn("Amina", page)
        self.assertIn("Brian", page)
        # Tina's booking (Tuesday 11:00) is not on Sam's week
        self.assertEqual(page.count("11:00–12:00"), 0)
        self.assertIn("08 Mar – 14 Mar 2027", page)

    def test_week_view_without_a_specialist_picks_one(self):
        page = self.html(self.get(f"?view=week&date=2027-03-{MON8:02d}"))
        self.assertIn("Mon 08 Mar", page)
        self.assertNotIn("All specialists", page)

    def test_staff_filter_and_cancelled_toggle(self):
        booking = self.book(at(MON8, 10), staff="s1")
        self.book(at(MON8, 11), staff="s2", customer=self.customer2)
        self.post(f"/{booking['id']}/cancel", version=str(booking["version"]), reason="test")
        day = f"date=2027-03-{MON8:02d}"
        page = self.html(self.get(f"?{day}"))
        self.assertNotIn("Amina", page)               # cancelled bookings are hidden by default
        self.assertIn("Brian", page)
        page = self.html(self.get(f"?{day}&cancelled=1"))
        self.assertIn("Amina", page)
        self.assertIn(">Cancelled<", page)
        page = self.html(self.get(f"?{day}&staff={self.s1}&cancelled=1"))
        self.assertIn("Amina", page)
        self.assertNotIn("Brian", page)

    def test_a_daylight_saving_tenant_shows_local_times_on_both_sides_of_the_change(self):
        self.set_config(timezone_name="Europe/London")
        london = ZoneInfo("Europe/London")
        before = datetime(2027, 3, 26, 10, 0, tzinfo=london).astimezone(UTC)    # GMT, Friday
        after = datetime(2027, 3, 29, 10, 0, tzinfo=london).astimezone(UTC)     # BST, Monday
        self.assertNotEqual(before.hour, after.hour)
        self.raw_booking(before)
        self.raw_booking(after)
        for day in ("2027-03-26", "2027-03-29"):
            with self.subTest(day=day):
                page = self.html(self.get(f"?date={day}"))
                self.assertIn("10:00–11:00", page)
                self.assertIn("Europe/London", page)
                row = re.search(r'<th scope="row" class="cal-time">10:00</th>(.*?)</tr>', page, re.S)
                self.assertIsNotNone(row)
                self.assertIn("Amina", row.group(1))

    def test_the_spring_forward_day_renders_without_losing_a_booking(self):
        self.set_config(timezone_name="Europe/London")
        start = datetime(2027, 3, 28, 0, 30, tzinfo=UTC)          # 00:30 GMT; ends 02:30 BST
        self.raw_booking(start, minutes=60)
        response = self.get("?date=2027-03-28")
        self.assertEqual(response.status_code, 200)
        self.assertIn("00:30–02:30", self.html(response))

    def test_a_booking_that_crosses_midnight_shows_on_both_days(self):
        self.raw_booking(at(MON8, 23, 30), minutes=60)
        first = self.html(self.get(f"?date=2027-03-{MON8:02d}"))
        second = self.html(self.get(f"?date=2027-03-{MON8 + 1:02d}"))
        self.assertIn("23:30–00:30", first)
        self.assertIn("&rarr;", first)               # continues on the next day
        self.assertIn("23:30–00:30", second)
        self.assertIn("&larr;", second)              # continued from the previous day

    def test_overlapping_items_share_a_cell_instead_of_breaking_the_grid(self):
        self.raw_booking(at(MON8, 10), minutes=60)
        self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 10, 30),
                  end_at=at(MON8, 11, 30), kind="break")
        page = self.html(self.get(f"?date=2027-03-{MON8:02d}&staff={self.s1}"))
        self.assertEqual(page.count("<tr>") - 1, page.count('class="cal-time"'))
        self.assertIn("Amina", page)
        self.assertIn("Break", page)

    def test_an_empty_day_and_a_business_without_specialists(self):
        page = self.html(self.get(f"?date=2027-03-{MON8:02d}"))
        self.assertIn("No bookings on this day", page)
        with superuser() as cur:
            self._wipe(cur)
        page = self.html(self.get(""))
        self.assertIn("No specialists yet", page)

    def test_phone_layout_has_a_day_list_and_no_inline_styles(self):
        self.book(at(MON8, 10))
        page = self.html(self.get(f"?date=2027-03-{MON8:02d}"))
        self.assertIn('class="cal-agenda"', page)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", page))
        self.assertIsNone(re.search(r"\sstyle=|\sonclick=|\sonchange=", page))

    def test_a_calendar_that_reaches_the_row_limit_says_so(self):
        self.book(at(MON8, 10), staff="s1")
        self.book(at(MON8, 11), staff="s2", customer=self.customer2)
        day = f"date=2027-03-{MON8:02d}"
        notice = "more entries than the calendar can show"
        self.assertNotIn(notice, self.html(self.get(f"?{day}")))
        with patch.object(bookings_service, "CALENDAR_ROW_LIMIT", 2):
            self.assertIn(notice, self.html(self.get(f"?{day}")))      # 2 bookings reach the limit
            # Choosing a specialist loads only their bookings (1 here), so the notice's advice works.
            page = self.html(self.get(f"?{day}&staff={self.s2}"))
            self.assertNotIn(notice, page)
            self.assertIn("Brian", page)

    def test_other_specialists_time_off_does_not_fill_the_limit_for_one_specialist(self):
        self.book(at(MON8, 10), staff="s2", customer=self.customer2)
        for hour in (9, 12):
            self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, hour),
                      end_at=at(MON8, hour + 1), kind="leave")
        day = f"date=2027-03-{MON8:02d}"
        notice = "more entries than the calendar can show"
        with patch.object(bookings_service, "CALENDAR_ROW_LIMIT", 2):
            self.assertIn(notice, self.html(self.get(f"?{day}")))        # 2 time-off rows (Sam)
            page = self.html(self.get(f"?{day}&staff={self.s2}"))         # Tina: 1 booking, no time off
            self.assertNotIn(notice, page)
            self.assertIn("Brian", page)
            self.assertNotIn("Leave", page)

    def test_bad_query_values_never_cause_an_error(self):
        for query in ("?date=garbage", "?view=month", "?staff=not-a-uuid", f"?staff={uuid.uuid4()}",
                      "?view=week&date=2027-13-45"):
            with self.subTest(query=query):
                self.assertEqual(self.get(query).status_code, 200)


# ===========================================================================================
class NewBookingTests(WorkspaceCase):
    def test_the_slot_buttons_are_exactly_what_availability_offers(self):
        page = self.html(self.get(f"/new?service_id={self.sid}&staff_id={self.s1}&date=2027-03-{MON8:02d}"))
        offered = self.slots("s1")
        self.assertTrue(offered)
        self.assertEqual(self.slot_values(page),
                         [f"{s.start_at.isoformat()}|{s.staff_id}" for s in offered])
        self.assertIn(">09:00<", page)

    def test_first_available_offers_the_union_of_start_times(self):
        page = self.html(self.get(f"/new?service_id={self.sid}&date=2027-03-{MON8:02d}"))
        expected = self.call(b.get_availability, self.sid, date(2027, 3, MON8), date(2027, 3, MON8),
                             None, now=NOW, secret=SECRET)
        self.assertEqual(self.slot_values(page), [f"{s.start_at.isoformat()}|" for s in expected])

    def test_booking_a_slot_creates_it_and_lands_on_the_detail(self):
        start = at(MON8, 10)
        response = self.post("/new", **self.new_form(start))
        self.assertEqual(response.status_code, 302, self.html(response)[:300])
        booking = self.rows("select id::text, status, source, staff_id::text, customer_id::text, "
                            "start_at from public.bookings where tenant_id = %s", (T1,))[0]
        self.assertTrue(response.headers["Location"].endswith(f"/bookings/{booking[0]}"))
        self.assertEqual((booking[1], booking[2], booking[3], booking[4], booking[5]),
                         ("confirmed", "dashboard", self.s1, self.customer, start))
        self.assertIn("bookings.booking_created", self.audit_actions())
        self.assertEqual(self.rows("select event from public.booking_events where tenant_id = %s "
                                   "order by id", (T1,))[0][0], "created")

    def test_a_taken_slot_shows_no_longer_available_and_creates_nothing(self):
        start = at(MON8, 10)
        self.book(start, staff="s1")
        response = self.post("/new", **self.new_form(start))
        self.assertEqual(response.status_code, 409)
        page = self.html(response)
        self.assertIn("no longer available", page)
        self.assertEqual(self.bookings_count(), 1)
        # the page is the form again, now without that time
        self.assertNotIn(f"{start.isoformat()}|{self.s1}", self.slot_values(page))

    def test_a_double_submit_creates_exactly_one_booking(self):
        form = self.new_form(at(MON8, 10))
        first = self.post("/new", **form)
        second = self.post("/new", **form)
        self.assertEqual((first.status_code, second.status_code), (302, 302))
        self.assertEqual(first.headers["Location"], second.headers["Location"])
        self.assertEqual(self.bookings_count(), 1)

    def test_the_same_token_cannot_be_reused_for_a_different_booking(self):
        form = self.new_form(at(MON8, 10))
        self.assertEqual(self.post("/new", **form).status_code, 302)
        other = {**form, "slot": f"{at(MON8, 12).isoformat()}|{self.s1}"}
        self.assertEqual(self.post("/new", **other).status_code, 409)
        self.assertEqual(self.bookings_count(), 1)

    def test_no_booking_outside_working_hours(self):
        for hour in (7, 18, 20):
            with self.subTest(hour=hour):
                response = self.post("/new", **self.new_form(at(MON8, hour)))
                self.assertEqual(response.status_code, 409)
        self.assertEqual(self.post("/new", **self.new_form(at(MON8 + 5, 10))).status_code, 409)  # Saturday
        self.assertEqual(self.bookings_count(), 0)

    def test_walk_in_starts_now(self):
        self.now = at(MON8, 10, 7) + timedelta(seconds=30)
        form = self.new_form(None, staff_id="", action="walkin", customer_id="", new_name="Wanjiru Test")
        response = self.post("/new", **form)
        self.assertEqual(response.status_code, 302, self.html(response)[:300])
        row = self.rows("select start_at, source, is_walk_in, status, customer_id::text "
                        "from public.bookings where tenant_id = %s", (T1,))[0]
        self.assertEqual(row[0], at(MON8, 10, 7))
        self.assertEqual((row[1], row[2], row[3]), ("walk_in", True, "confirmed"))
        contact = self.rows("select identity_kind, wa_id, name, phone_normalized from public.customers "
                            "where id = %s", (row[4],))[0]
        self.assertEqual(contact[0], "phone_only")
        self.assertTrue(contact[1].startswith("walkin:"))
        self.assertEqual((contact[2], contact[3]), ("Wanjiru Test", None))

    def test_a_walk_in_double_submit_makes_one_booking_and_one_contact(self):
        self.now = at(MON8, 10, 7)
        form = self.new_form(None, staff_id="", action="walkin", customer_id="", new_name="Wanjiru Test")
        before = len(self.customer_ids())
        self.assertEqual(self.post("/new", **form).status_code, 302)
        self.assertEqual(self.post("/new", **form).status_code, 302)
        self.assertEqual(self.bookings_count(), 1)
        self.assertEqual(len(self.customer_ids()), before + 1)

    def test_a_walk_in_outside_working_hours_is_refused_and_leaves_no_contact(self):
        self.now = at(MON8, 21, 0)
        before = len(self.customer_ids())
        form = self.new_form(None, staff_id="", action="walkin", customer_id="", new_name="Wanjiru Test")
        response = self.post("/new", **form)
        self.assertEqual(response.status_code, 409)
        self.assertEqual((self.bookings_count(), len(self.customer_ids())), (0, before))

    def test_a_new_phone_number_creates_a_phone_only_contact_that_is_never_messaged(self):
        form = self.new_form(at(MON8, 10), customer_id="", new_name="Otieno Test",
                             new_phone="+254 700 000 041")
        self.assertEqual(self.post("/new", **form).status_code, 302)
        contact = self.rows(
            "select identity_kind, wa_id, phone_normalized, name, metadata->>'source' "
            "from public.customers where tenant_id = %s and wa_id like 'phone:%%'", (T1,))
        self.assertEqual(contact, [("phone_only", "phone:+254700000041", "+254700000041",
                                    "Otieno Test", "dashboard")])
        self.assertIn("bookings.customer_created", self.audit_actions())
        # the same number again reuses that contact instead of creating a second one
        again = self.new_form(at(MON8, 12), customer_id="", new_name="Otieno T.", new_phone="+254700000041")
        self.assertEqual(self.post("/new", **again).status_code, 302)
        self.assertEqual(self.rows("select count(*) from public.customers where tenant_id = %s "
                                   "and wa_id like 'phone:%%'", (T1,))[0][0], 1)
        self.assertEqual(self.rows("select count(distinct customer_id) from public.bookings "
                                   "where tenant_id = %s", (T1,))[0][0], 1)
        self.send_mocks[0].assert_not_called()
        self.send_mocks[1].assert_not_called()

    def test_a_whatsapp_customer_with_that_number_is_used_instead(self):
        with superuser() as cur:
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, "
                        "'254700000042', 'Halima Test') returning id", (T1,))
            whatsapp = str(cur.fetchone()[0])
        form = self.new_form(at(MON8, 10), customer_id="", new_name="Someone Else",
                             new_phone="+254700000042")
        self.assertEqual(self.post("/new", **form).status_code, 302)
        self.assertEqual(self.rows("select customer_id::text from public.bookings where tenant_id = %s",
                                   (T1,))[0][0], whatsapp)
        self.assertEqual(self.rows("select count(*) from public.customers where tenant_id = %s "
                                   "and wa_id like '%%700000042'", (T1,))[0][0], 1)

    def test_a_bad_phone_number_is_a_form_error_not_a_crash(self):
        form = self.new_form(at(MON8, 10), customer_id="", new_name="X Test", new_phone="0700 000 043")
        response = self.post("/new", **form)
        self.assertEqual(response.status_code, 400)
        self.assertIn("international format", self.html(response))
        self.assertEqual(self.bookings_count(), 0)

    def test_a_customer_is_required(self):
        response = self.post("/new", **self.new_form(at(MON8, 10), customer_id=""))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.bookings_count(), 0)

    def test_customer_search_lists_existing_customers_by_name_and_phone(self):
        page = self.html(self.post("/new", q="amina", service_id=self.sid, date="2027-03-08",
                                   form_token="t" * 12))
        self.assertIn("Amina Test", page)
        self.assertNotIn("Brian Test", page)
        digits = self.rows("select wa_id from public.customers where id = %s", (self.customer2,))[0][0]
        page = self.html(self.post("/new", q=digits[-6:], form_token="t" * 12))
        self.assertIn("Brian Test", page)
        self.assertNotIn("Amina Test", page)

    def test_customers_of_another_business_are_never_listed_or_accepted(self):
        foreign = self.new_customer("Zuri Foreign", tenant=T2)
        page = self.html(self.post("/new", q="Zuri", form_token="t" * 12))
        self.assertNotIn("Zuri Foreign", page)
        response = self.post("/new", **self.new_form(at(MON8, 10), customer_id=foreign))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.bookings_count(), 0)

    def test_personal_fields_in_the_url_are_ignored(self):
        # Search, new contact details, the picked customer and notes are accepted from the POSTed
        # form only; the URL may carry just the service, specialist and date for the slot list.
        page = self.html(self.get(
            f"/new?service_id={self.sid}&staff_id={self.s1}&date=2027-03-{MON8:02d}"
            f"&q=amina&customer_id={self.customer}&new_name=Zed+Url&new_phone=%2B254700000077"
            f"&notes=url-note"))
        self.assertTrue(self.slot_values(page))          # the slot prefill still works
        for leaked in ("Amina Test", "Zed Url", "254700000077", "url-note"):
            self.assertNotIn(leaked, page)
        self.assertIn(f'value="2027-03-{MON8:02d}"', page)

    def test_the_form_offers_no_notify_option_and_sends_nothing(self):
        page = self.html(self.get(f"/new?service_id={self.sid}&date=2027-03-{MON8:02d}"))
        self.assertNotIn("otify", page)
        self.assertIn("Walk-in (start now)", page)
        self.post("/new", **self.new_form(at(MON8, 10)))
        self.send_mocks[0].assert_not_called()
        self.send_mocks[1].assert_not_called()

    def test_an_archived_service_is_not_offered(self):
        self.call(b.set_service_active, self.sid, False)
        page = self.html(self.get("/new"))
        self.assertNotIn(f'value="{self.sid}"', page)


# ===========================================================================================
class DetailTests(WorkspaceCase):
    def detail(self, booking, **kw):
        return self.get(f"/{booking['id']}", **kw)

    def test_the_detail_shows_customer_service_note_and_history(self):
        booking = self.book(at(MON8, 10), notes="Bring photos")
        page = self.html(self.detail(booking))
        self.assertIn(booking["reference"], page)
        self.assertIn("Amina Test", page)
        self.assertIn(f"/enquiries/{self.customer}", page)
        self.assertIn("Haircut", page)
        self.assertIn("Sam", page)
        self.assertIn("Mon 08 Mar 10:00", page)
        self.assertIn("Bring photos", page)
        self.assertIn("Booking created", page)
        self.assertIn("Booking confirmed automatically", page)
        self.assertIn("Owner", page)

    def test_a_phone_only_customer_is_labelled_and_has_no_conversation_link(self):
        form = self.new_form(at(MON8, 10), customer_id="", new_name="Otieno Test",
                             new_phone="+254700000044")
        response = self.post("/new", **form)
        page = self.html(self.client.get(response.headers["Location"]))
        self.assertIn("has not messaged you on WhatsApp", page)
        self.assertNotIn("Open the WhatsApp conversation", page)

    def test_a_booking_with_a_conversation_links_to_it(self):
        conversation = self.conversation_for(self.customer)
        booking_id = self.raw_booking(at(MON8, 10), conversation=conversation)
        page = self.html(self.get(f"/{booking_id}"))
        self.assertIn(f"/t/{T1}/inbox/{conversation}", page)

    def test_confirm_a_pending_booking(self):
        self.set_config(enabled=True, auto_confirm=False)
        booking = self.book(at(MON8, 10))
        self.assertEqual(booking["status"], "pending")
        page = self.html(self.detail(booking))
        self.assertIn(">Confirm<", page)
        response = self.post(f"/{booking['id']}/status", status="confirmed", version=str(booking["version"]))
        self.assertEqual(response.status_code, 302)
        row = self.rows("select status, version from public.bookings where id = %s", (booking["id"],))[0]
        self.assertEqual(row, ("confirmed", booking["version"] + 1))
        self.assertIn("Booking confirmed.", self.html(self.client.get(response.headers["Location"])))
        self.assertIn("bookings.booking_status_changed", self.audit_actions())

    def test_complete_and_no_show_follow_the_allowed_transitions(self):
        booking = self.book(at(MON8, 10))
        path = f"/{booking['id']}/status"
        # before the start time: not offered, and refused if posted anyway
        self.assertNotIn("Mark completed", self.html(self.detail(booking)))
        self.assertEqual(self.post(path, status="completed", version="1").status_code, 409)
        self.now = at(MON8, 12)
        page = self.html(self.detail(booking))
        self.assertIn("Mark completed", page)
        self.assertIn("Mark no-show", page)
        self.assertEqual(self.post(path, status="completed", version=str(booking["version"])).status_code, 302)
        self.assertEqual(self.rows("select status from public.bookings where id = %s",
                                   (booking["id"],))[0][0], "completed")
        # a closed booking cannot be cancelled or confirmed again
        self.assertEqual(self.post(path, status="confirmed").status_code, 409)
        # the owner may correct a closed booking
        self.assertEqual(self.post(path, status="no_show").status_code, 302)
        self.assertEqual(self.rows("select status from public.bookings where id = %s",
                                   (booking["id"],))[0][0], "no_show")
        events = [r[0] for r in self.rows("select event from public.booking_events where booking_id = %s "
                                          "order by id", (booking["id"],))]
        self.assertEqual(events.count("status_changed"), 2)

    def test_staff_cannot_correct_a_closed_booking(self):
        booking = self.book(at(MON8, 10))
        self.now = at(MON8, 12)
        self.post(f"/{booking['id']}/status", status="completed")
        self.login(TENANT_ONE_STAFF_USER_ID)
        page = self.html(self.detail(booking))
        self.assertNotIn("Mark no-show", page)
        self.assertEqual(self.post(f"/{booking['id']}/status", status="no_show").status_code, 409)

    def test_an_unknown_status_is_refused(self):
        booking = self.book(at(MON8, 10))
        self.assertEqual(self.post(f"/{booking['id']}/status", status="cancelled").status_code, 400)
        self.assertEqual(self.post(f"/{booking['id']}/status", status="pending").status_code, 400)

    def test_a_stale_form_is_refused_cleanly_with_a_reload_link(self):
        booking = self.book(at(MON8, 10))
        self.now = at(MON8, 12)
        stale = str(booking["version"])
        self.assertEqual(self.post(f"/{booking['id']}/note", notes="first", version=stale).status_code, 302)
        for path, form in ((f"/{booking['id']}/note", {"notes": "second"}),
                           (f"/{booking['id']}/status", {"status": "completed"}),
                           (f"/{booking['id']}/cancel", {"reason": "x"})):
            with self.subTest(path=path):
                response = self.post(path, version=stale, **form)
                self.assertEqual(response.status_code, 409)
                page = self.html(response)
                self.assertIn("changed by someone else", page)
                self.assertIn("Reload", page)
        self.assertEqual(self.rows("select status, notes from public.bookings where id = %s",
                                   (booking["id"],))[0], ("confirmed", "first"))

    def test_cancel_asks_first_then_cancels_with_a_reason(self):
        booking = self.book(at(MON8, 10))
        page = self.html(self.get(f"/{booking['id']}/cancel"))
        self.assertIn("Cancel booking", page)
        self.assertIn(f'action="/t/{T1}/bookings/{booking["id"]}/cancel"', page)
        response = self.post(f"/{booking['id']}/cancel", reason="Customer called",
                             version=str(booking["version"]))
        self.assertEqual(response.status_code, 302)
        row = self.rows("select status, cancel_reason, cancelled_by_type from public.bookings "
                        "where id = %s", (booking["id"],))[0]
        self.assertEqual(row, ("cancelled", "Customer called", "staff"))
        page = self.html(self.client.get(response.headers["Location"]))
        self.assertIn("Booking cancelled.", page)
        self.assertIn("Customer called", page)
        self.assertNotIn("Cancel booking</a>", page)
        # a cancelled booking cannot be cancelled again
        self.assertEqual(self.post(f"/{booking['id']}/cancel", reason="again").status_code, 409)

    def test_staff_cannot_cancel_or_move_inside_the_cutoff_but_the_owner_can(self):
        soon = self.now + timedelta(hours=1)                       # cut-off is 2 hours
        staff_booking = self.raw_booking(soon, minutes=30)
        owner_booking = self.raw_booking(soon, minutes=30, staff=self.s2)
        self.login(TENANT_ONE_STAFF_USER_ID)
        page = self.html(self.get(f"/{staff_booking}"))
        self.assertIn("only an owner can cancel or move it", page)
        self.assertNotIn("Cancel booking</a>", page)
        self.assertNotIn(">Reschedule<", page)
        cancel = self.post(f"/{staff_booking}/cancel", reason="x")
        self.assertEqual(cancel.status_code, 409)
        self.assertIn("Ask an owner", self.html(cancel))
        move = self.post(f"/{staff_booking}/reschedule", slot=f"{at(MON8, 10).isoformat()}|{self.s1}")
        self.assertEqual(move.status_code, 409)
        self.assertEqual(self.rows("select status from public.bookings where id = %s",
                                   (staff_booking,))[0][0], "confirmed")
        self.login(TENANT_ONE_OWNER_USER_ID)
        self.assertEqual(self.post(f"/{owner_booking}/cancel", reason="override").status_code, 302)
        self.assertEqual(self.rows("select status from public.bookings where id = %s",
                                   (owner_booking,))[0][0], "cancelled")

    def test_staff_can_cancel_outside_the_cutoff(self):
        booking = self.book(at(MON8, 10))
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.post(f"/{booking['id']}/cancel", reason="x",
                                   version=str(booking["version"])).status_code, 302)

    def test_reschedule_shows_free_times_and_moves_the_booking(self):
        booking = self.book(at(MON8, 10))
        page = self.html(self.get(f"/{booking['id']}/reschedule?date=2027-03-{MON8 + 1:02d}"))
        slots = self.slot_values(page)
        self.assertTrue(slots)
        target = f"{at(MON8 + 1, 14).isoformat()}|{self.s1}"
        self.assertIn(target, slots)
        response = self.post(f"/{booking['id']}/reschedule", slot=target, version=str(booking["version"]))
        self.assertEqual(response.status_code, 302, self.html(response)[:300])
        row = self.rows("select start_at, rescheduled_from_start_at from public.bookings where id = %s",
                        (booking["id"],))[0]
        self.assertEqual(row, (at(MON8 + 1, 14), at(MON8, 10)))
        page = self.html(self.client.get(response.headers["Location"]))
        self.assertIn("Moved from Mon 08 Mar 10:00 to Tue 09 Mar 14:00", page)

    def test_a_booking_can_be_moved_within_its_own_time(self):
        booking = self.book(at(MON8, 10))
        page = self.html(self.get(f"/{booking['id']}/reschedule?date=2027-03-{MON8:02d}"))
        self.assertIn(f"{at(MON8, 10, 15).isoformat()}|{self.s1}", self.slot_values(page))

    def test_rescheduling_onto_a_taken_slot_is_refused(self):
        booking = self.book(at(MON8, 10))
        self.book(at(MON8, 14), customer=self.customer2)
        response = self.post(f"/{booking['id']}/reschedule", slot=f"{at(MON8, 14).isoformat()}|{self.s1}",
                             version=str(booking["version"]))
        self.assertEqual(response.status_code, 409)
        self.assertIn("no longer available", self.html(response))
        self.assertEqual(self.rows("select start_at from public.bookings where id = %s",
                                   (booking["id"],))[0][0], at(MON8, 10))

    def test_a_cancelled_booking_cannot_be_rescheduled(self):
        booking = self.book(at(MON8, 10))
        self.post(f"/{booking['id']}/cancel", reason="x")
        response = self.post(f"/{booking['id']}/reschedule", slot=f"{at(MON8, 14).isoformat()}|{self.s1}")
        self.assertEqual(response.status_code, 409)
        self.assertIn("not allowed", self.html(response))

    def test_the_internal_note_is_saved_and_shown(self):
        booking = self.book(at(MON8, 10))
        response = self.post(f"/{booking['id']}/note", notes="Prefers Sam", version=str(booking["version"]))
        self.assertEqual(response.status_code, 302)
        page = self.html(self.client.get(response.headers["Location"]))
        self.assertIn("Prefers Sam", page)
        self.assertIn("Internal note changed", page)
        self.assertNotIn("Prefers Sam", [r[0] for r in self.rows(
            "select detail::text from public.booking_events where booking_id = %s", (booking["id"],))])


# ===========================================================================================
class ListTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.b_sam = self.book(at(MON8, 10), staff="s1")
        self.b_tina = self.book(at(MON8, 11), staff="s2", customer=self.customer2, source="phone")
        self.b_walk = self.book(at(MON8 + 1, 9), staff="s1", source="walk_in")
        self.post(f"/{self.b_walk['id']}/cancel", reason="x")

    def refs(self, query=""):
        page = self.html(self.get(f"/list?{query}"))
        return set(re.findall(r"BK-[A-Z2-7]{6}", page)), page

    def test_the_list_shows_every_column(self):
        refs, page = self.refs()
        self.assertEqual(refs, {self.b_sam["reference"], self.b_tina["reference"], self.b_walk["reference"]})
        for heading in ("Reference", "When", "Customer", "Service", "Specialist", "Status", "Booked through"):
            self.assertIn(f"<th>{heading}</th>", page)
        self.assertIn("Mon 08 Mar 10:00", page)
        self.assertIn("Phone", page)
        self.assertIn("Walk-in", page)

    def test_filters(self):
        self.assertEqual(self.refs("status=cancelled")[0], {self.b_walk["reference"]})
        self.assertEqual(self.refs("status=confirmed&staff=" + self.s2)[0], {self.b_tina["reference"]})
        self.assertEqual(self.refs("source=phone")[0], {self.b_tina["reference"]})
        self.assertEqual(self.refs("from=2027-03-09&to=2027-03-09")[0], {self.b_walk["reference"]})
        self.assertEqual(self.refs("from=2027-03-08&to=2027-03-08")[0],
                         {self.b_sam["reference"], self.b_tina["reference"]})

    def test_search_by_name_phone_and_reference(self):
        self.assertEqual(self.refs("q=brian")[0], {self.b_tina["reference"]})
        digits = self.rows("select wa_id from public.customers where id = %s", (self.customer2,))[0][0]
        self.assertEqual(self.refs(f"q={digits[-7:]}")[0], {self.b_tina["reference"]})
        self.assertEqual(self.refs("q=" + self.b_sam["reference"].lower())[0], {self.b_sam["reference"]})
        self.assertEqual(self.refs("q=%25")[0], set())          # wildcards are plain text
        self.assertEqual(self.refs("q=nobody-here")[0], set())

    def test_default_range_starts_today_and_can_show_the_past(self):
        old = self.raw_booking(at(1, 10) - timedelta(days=20), staff=self.s2)
        ref_old = self.rows("select reference from public.bookings where id = %s", (old,))[0][0]
        self.assertNotIn(ref_old, self.refs()[0])
        self.assertIn(ref_old, self.refs("from=")[0])

    def test_pagination(self):
        for i in range(25):
            self.raw_booking(at(MON8, 10) + timedelta(days=7 + i), staff=self.s2)
        refs, page = self.refs()
        self.assertEqual(len(refs), 25)
        self.assertIn("Page 1 of 2", page)
        refs2, page2 = self.refs("page=2")
        self.assertEqual(len(refs2), 3)
        self.assertEqual(refs & refs2, set())
        self.assertIn("Page 2 of 2", page2)
        self.assertEqual(self.get("/list?page=abc").status_code, 200)
        self.assertEqual(self.get("/list?page=99").status_code, 200)

    def test_garbage_filters_are_ignored(self):
        self.assertEqual(self.get("/list?status=zzz&source=zzz&staff=zzz&from=zzz&to=zzz").status_code, 200)

    def test_an_empty_result_has_an_empty_state(self):
        self.assertIn("No bookings match", self.html(self.get("/list?q=nobody-here")))


# ===========================================================================================
class PermissionAndIsolationTests(WorkspaceCase):
    def test_staff_can_view_create_confirm_cancel_reschedule_and_complete(self):
        self.login(TENANT_ONE_STAFF_USER_ID)
        for path in ("", "/list", "/new"):
            self.assertEqual(self.get(path).status_code, 200, path)
        created = self.post("/new", **self.new_form(at(MON8, 10)))
        self.assertEqual(created.status_code, 302)
        booking_id = created.headers["Location"].rsplit("/", 1)[1]
        self.assertEqual(self.get(f"/{booking_id}").status_code, 200)
        self.assertEqual(self.post(f"/{booking_id}/reschedule",
                                   slot=f"{at(MON8, 12).isoformat()}|{self.s1}").status_code, 302)
        self.now = at(MON8, 14)
        self.assertEqual(self.post(f"/{booking_id}/status", status="completed").status_code, 302)
        row = self.rows("select e.actor_type from public.booking_events e where booking_id = %s "
                        "order by id desc limit 1", (booking_id,))[0]
        self.assertEqual(row[0], "staff")

    def test_a_stranger_gets_403_everywhere(self):
        booking = self.book(at(MON8, 10))
        self.login(OUTSIDER_USER_ID)
        for path in ("", "/list", "/new", f"/{booking['id']}", f"/{booking['id']}/cancel",
                     f"/{booking['id']}/reschedule"):
            self.assertEqual(self.get(path).status_code, 403, path)
        for path in ("/new", f"/{booking['id']}/status", f"/{booking['id']}/cancel",
                     f"/{booking['id']}/note", f"/{booking['id']}/reschedule"):
            self.assertEqual(self.post(path, status="completed").status_code, 403, path)

    def test_another_businesses_owner_cannot_reach_this_one(self):
        booking = self.book(at(MON8, 10))
        self.login(TENANT_TWO_OWNER_USER_ID)
        self.assertEqual(self.get(f"/{booking['id']}").status_code, 403)

    def test_a_booking_id_from_another_business_is_a_404_for_every_action(self):
        self.set_config(tenant=T2, enabled=True)
        service = self.call(b.create_service, tenant=T2, name="Foreign cut", duration_minutes=30)
        staff = self.call(b.create_staff, tenant=T2, display_name="Foreign Sam")
        self.call(b.assign_staff_to_service, str(service["id"]), str(staff["id"]), tenant=T2)
        self.call(b.replace_schedule, str(staff["id"]), None, [
            {"weekday": 1, "start_time": datetime(2027, 1, 1, 9).time(),
             "end_time": datetime(2027, 1, 1, 17).time()}], tenant=T2)
        foreign_customer = self.new_customer("Zuri Foreign", tenant=T2)
        foreign = self.call(b.create_booking, foreign_customer, str(service["id"]), str(staff["id"]),
                            at(MON8, 10), "dashboard", f"key-{uuid.uuid4()}", OWNER, now=NOW, tenant=T2)
        fid = foreign["id"]
        for path in (f"/{fid}", f"/{fid}/cancel", f"/{fid}/reschedule"):
            self.assertEqual(self.get(path).status_code, 404, path)
        for path, form in ((f"/{fid}/status", {"status": "completed"}), (f"/{fid}/cancel", {}),
                           (f"/{fid}/note", {"notes": "x"}),
                           (f"/{fid}/reschedule", {"slot": f"{at(MON8, 12).isoformat()}|{staff['id']}"})):
            self.assertEqual(self.post(path, **form).status_code, 404, path)
        self.assertEqual(self.rows("select status from public.bookings where id = %s", (fid,))[0][0],
                         "confirmed")
        # and the foreign booking does not appear in this business's list or calendar
        self.assertNotIn(foreign["reference"], self.html(self.get("/list")))
        self.assertNotIn("Zuri", self.html(self.get(f"?date=2027-03-{MON8:02d}")))

    def test_every_post_needs_the_csrf_token(self):
        booking = self.book(at(MON8, 10))
        for path in ("/new", f"/{booking['id']}/status", f"/{booking['id']}/cancel",
                     f"/{booking['id']}/note", f"/{booking['id']}/reschedule"):
            response = self.client.post(f"{self.base}{path}", data={"status": "completed"})
            self.assertEqual(response.status_code, 400, path)
        self.assertEqual(self.rows("select status from public.bookings where id = %s",
                                   (booking["id"],))[0][0], "confirmed")

    def test_the_malformed_booking_id_is_a_404(self):
        self.assertEqual(self.get("/not-a-uuid").status_code, 404)


# ===========================================================================================
class GateAndCardTests(WorkspaceCase):
    def paths(self, booking_id):
        return ["", "/list", "/new", f"/{booking_id}", f"/{booking_id}/cancel", f"/{booking_id}/reschedule"]

    def hidden_everywhere(self, booking_id):
        for path in self.paths(booking_id):
            self.assertEqual(self.get(path).status_code, 404, path)
        for path in ("/new", f"/{booking_id}/status", f"/{booking_id}/cancel", f"/{booking_id}/note",
                     f"/{booking_id}/reschedule"):
            self.assertEqual(self.post(path, status="completed").status_code, 404, path)

    def test_with_the_flag_off_the_live_pages_are_empty_and_the_cards_are_hidden(self):
        # T1033: a services business with bookings off gets an empty state (not a 404) on the live
        # pages and still cannot create, move or cancel anything; the cards stay hidden.
        booking = self.book(at(MON8, 10))
        conversation = self.conversation_for(self.customer)
        self.set_config(enabled=False)
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()
        for path in self.paths(booking["id"]):
            response = self.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn("Bookings are off", self.html(response), path)
            self.assertNotIn(booking["reference"], self.html(response), path)
        for path in ("/new", f"/{booking['id']}/status", f"/{booking['id']}/cancel",
                     f"/{booking['id']}/note", f"/{booking['id']}/reschedule"):
            self.assertEqual(self.post(path, status="completed").status_code, 404, path)
        self.assertNotIn("Today's bookings", self.html(self.client.get(f"/t/{T1}/")))
        self.assertNotIn("Upcoming booking", self.html(self.client.get(f"/t/{T1}/inbox/{conversation}")))
        self.assertNotIn("<h2>Bookings</h2>", self.html(self.client.get(
            f"/t/{T1}/enquiries/{self.customer}")))

    def test_with_the_products_model_every_route_is_a_404_and_the_cards_are_hidden(self):  # noqa: E501
        booking = self.book(at(MON8, 10))
        self.set_model("products")
        self.hidden_everywhere(booking["id"])
        customer_page = self.html(self.client.get(f"/t/{T1}/enquiries/{self.customer}"))
        self.assertNotIn("<h2>Bookings</h2>", customer_page)
        self.assertNotIn("Today's bookings", self.html(self.client.get(f"/t/{T1}/")))

    def test_the_customer_page_has_a_bookings_card(self):
        upcoming = self.book(at(MON8, 10))
        past = self.raw_booking(NOW - timedelta(days=3), status="completed")
        other = self.book(at(MON8, 12), customer=self.customer2)
        page = self.html(self.client.get(f"/t/{T1}/enquiries/{self.customer}"))
        self.assertIn("<h2>Bookings</h2>", page)
        self.assertIn(f"/bookings/{upcoming['id']}", page)
        self.assertIn(f"/bookings/{past}", page)
        self.assertNotIn(f"/bookings/{other['id']}", page)
        self.assertIn("Completed", page)

    def test_the_overview_shows_todays_bookings(self):
        self.now = at(MON8, 9)
        today = self.book(at(MON8, 10))
        cancelled = self.book(at(MON8, 11), customer=self.customer2)
        self.post(f"/{cancelled['id']}/cancel", version="1")
        tomorrow = self.book(at(MON8 + 1, 10), staff="s2")
        page = self.html(self.client.get(f"/t/{T1}/"))
        self.assertIn("Today's bookings", page)
        self.assertIn(f"/bookings/{today['id']}", page)
        self.assertNotIn(f"/bookings/{tomorrow['id']}", page)
        self.assertNotIn(f"/bookings/{cancelled['id']}", page)
        self.assertIn("1 today", page)

    def test_the_overview_card_says_so_on_a_quiet_day(self):
        self.assertIn("No bookings today", self.html(self.client.get(f"/t/{T1}/")))

    def test_the_inbox_header_shows_the_upcoming_booking_chip(self):
        conversation = self.conversation_for(self.customer)
        page = self.html(self.client.get(f"/t/{T1}/inbox/{conversation}"))
        self.assertNotIn("Upcoming booking", page)
        booking = self.book(at(MON8, 10))
        later = self.book(at(MON8 + 2, 10))
        page = self.html(self.client.get(f"/t/{T1}/inbox/{conversation}"))
        self.assertIn("Upcoming booking: Mon 08 Mar 10:00", page)
        chip = page[page.index('class="booking-chip"'):]
        chip = chip[:chip.index("</a>")]
        self.assertIn(f"/bookings/{booking['id']}", chip)
        self.assertNotIn(f"/bookings/{later['id']}", chip)  # the header chip is the NEXT booking only

    def test_a_lookup_failure_does_not_break_the_page_it_decorates(self):
        with patch("platform_admin.services.bookings.todays_bookings", side_effect=RuntimeError("boom")):
            response = self.client.get(f"/t/{T1}/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Today's bookings", self.html(response))

    def test_pages_render_without_inline_scripts_styles_or_external_assets(self):
        booking = self.book(at(MON8, 10))
        for path in ("", "/list", "/new", f"/new?service_id={self.sid}&date=2027-03-08", f"/{booking['id']}",
                     f"/{booking['id']}/cancel", f"/{booking['id']}/reschedule"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                page = self.html(response)
                self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", page))
                self.assertIsNone(re.search(r"\sstyle=|\son[a-z]+=", page))
                # Random CSRF tokens can contain "cdn" by chance, so blank only those inputs
                # (either attribute order); any other hidden value is still scanned.
                without_tokens = re.sub(
                    r'<input\b(?=[^>]*\bname="csrf_token")[^>]*>', "<input>", page)
                self.assertNotIn("cdn", without_tokens.lower())
                self.assertIn('class="subnav"', page)
                self.assertIn(">Calendar<", page)
                self.assertIn(">List<", page)
        self.assertEqual(self.get("/services").status_code, 200)
        self.assertIn(">Calendar<", self.html(self.get("/services")))
