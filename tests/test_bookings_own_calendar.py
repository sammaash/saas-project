"""Bookings Phase 5a (decision D-4): the optional "staff see only their own bookings" rule.

``configuration.bookings.staff_see_own_only`` (default false). Off: every member sees every
calendar, exactly as before. On: a staff login sees and changes only bookings assigned to its own
staff profile (404 for any other booking id), owners are unaffected, and a login with no linked
profile sees nothing. Enforced in the service layer; the route tests below also prove the pages.
Everything is fictional; nothing is sent.
"""

from __future__ import annotations

import re
from datetime import timedelta

from platform_admin.services import bookings as service
from platform_admin.services.validation import ServiceError
from saas import bookings as b
from tests.saas_test_support import TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID
from tests.test_bookings_dashboard import T1
from tests.test_bookings_db import MON8, NOW, at, superuser
from tests.test_bookings_workspace import WorkspaceCase

STAFF_USER, OWNER_USER = TENANT_ONE_STAFF_USER_ID, TENANT_ONE_OWNER_USER_ID
GOOD = {"slot_granularity_minutes": "30", "min_notice_minutes": "120", "max_advance_days": "45",
        "cancellation_cutoff_hours": "6", "approval": "manual"}


class OwnCalendarCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.mine = self.book(at(MON8, 10), staff="s1")           # Sam, the staff login's profile
        self.theirs = self.book(at(MON8, 12), staff="s2", customer=self.customer2)   # Tina, Brian
        self.mine_id, self.theirs_id = str(self.mine["id"]), str(self.theirs["id"])
        self.mine_ref, self.theirs_ref = self.mine["reference"], self.theirs["reference"]
        self.link_staff_login(self.s1)

    def link_staff_login(self, staff_id):
        with superuser() as cur:
            cur.execute("update public.booking_staff set user_id = null where tenant_id = %s "
                        "and user_id = %s", (T1, STAFF_USER))
            if staff_id:
                cur.execute("update public.booking_staff set user_id = %s where id = %s",
                            (STAFF_USER, staff_id))

    def rule(self, on):
        self.set_config(enabled=True, **({"staff_see_own_only": True} if on else {}))

    def event_count(self, booking_id):
        return self.rows("select count(*) from public.booking_events where booking_id = %s",
                         (booking_id,))[0][0]

    def state(self, booking_id):
        return self.rows("select status, version, notes, start_at, staff_id from public.bookings "
                         "where id = %s", (booking_id,))[0]


# ===========================================================================================
class SettingTests(OwnCalendarCase):
    def test_default_is_false_and_parses_strictly(self):
        self.assertFalse(b.parse_settings({"bookings": {"enabled": True}}, "UTC").staff_see_own_only)
        for junk in ("true", 1, "yes", None):
            self.assertFalse(b.parse_settings({"bookings": {"staff_see_own_only": junk}},
                                              "UTC").staff_see_own_only)
        self.assertTrue(b.parse_settings({"bookings": {"staff_see_own_only": True}},
                                         "UTC").staff_see_own_only)

    def test_core_update_accepts_only_a_boolean(self):
        self.assertTrue(self.call(b.update_settings, {"staff_see_own_only": True})["staff_see_own_only"])
        for bad in ("yes", 1, None):
            with self.assertRaises(b.InvalidInput):
                self.call(b.update_settings, {"staff_see_own_only": bad})

    def test_owner_saves_it_in_the_settings_form_and_other_settings_survive(self):
        self.login(OWNER_USER)
        page = self.html(self.get("/settings"))
        self.assertIn('name="staff_see_own_only"', page)
        self.assertNotIn('name="staff_see_own_only" value="1" checked', page)       # off by default
        response = self.post("/settings", **GOOD, staff_scope_form="1", staff_see_own_only="1")
        self.assertEqual(response.status_code, 302)
        section = self.config()["bookings"]
        self.assertIs(section["staff_see_own_only"], True)
        self.assertEqual(section["slot_granularity_minutes"], 30)
        self.assertIn('name="staff_see_own_only" value="1" checked', self.html(self.get("/settings")))
        self.assertIn("bookings.settings_saved", self.audit_actions())

    def test_unticking_turns_it_off_but_a_post_without_the_box_leaves_it_alone(self):
        self.login(OWNER_USER)
        self.post("/settings", **GOOD, staff_scope_form="1", staff_see_own_only="1")
        self.post("/settings", **GOOD)                                    # an older form: no marker
        self.assertIs(self.config()["bookings"]["staff_see_own_only"], True)
        self.post("/settings", **GOOD, staff_scope_form="1")              # box unticked
        self.assertIs(self.config()["bookings"]["staff_see_own_only"], False)

    def test_staff_cannot_change_it(self):
        self.login(STAFF_USER)
        self.assertEqual(self.post("/settings", **GOOD, staff_scope_form="1",
                                   staff_see_own_only="1").status_code, 403)
        self.assertNotIn("staff_see_own_only", self.config()["bookings"])


# ===========================================================================================
class OffByDefaultTests(OwnCalendarCase):
    """Rule off (the default, or explicitly false): behaviour is exactly what it was."""

    def check_everything_visible(self):
        self.login(STAFF_USER)
        listing = self.html(self.get("/list?from="))
        self.assertIn(self.mine_ref, listing)
        self.assertIn(self.theirs_ref, listing)
        day = self.html(self.get(f"?date=2027-03-{MON8:02d}"))
        self.assertIn("Sam", day)
        self.assertIn("Tina", day)
        self.assertIn('<option value="">All specialists</option>', day)
        for booking_id in (self.mine_id, self.theirs_id):
            self.assertEqual(self.get(f"/{booking_id}").status_code, 200)
            self.assertEqual(self.get(f"/{booking_id}/cancel").status_code, 200)
        self.assertEqual(self.post(f"/{self.theirs_id}/note", notes="x").status_code, 302)
        new = self.html(self.get(f"/new?service_id={self.sid}"))
        self.assertIn("Tina", new)
        self.assertIn("First available", new)

    def test_unset(self):
        self.check_everything_visible()

    def test_explicitly_false(self):
        self.set_config(enabled=True, staff_see_own_only=False)
        self.check_everything_visible()

    def test_staff_without_a_profile_also_see_everything_while_it_is_off(self):
        self.link_staff_login(None)
        self.check_everything_visible()


# ===========================================================================================
class StaffRestrictedTests(OwnCalendarCase):
    def setUp(self):
        super().setUp()
        self.rule(True)
        self.login(STAFF_USER)

    def test_list_shows_only_their_own_bookings_whatever_the_url_says(self):
        for query in ("/list?from=", f"/list?from=&staff={self.s2}", "/list?from=&q=BK"):
            page = self.html(self.get(query))
            self.assertIn(self.mine_ref, page, query)
            self.assertNotIn(self.theirs_ref, page, query)
        data = service.list_page(self.settings, T1, {"from": "", "staff": self.s2},
                                 now=NOW, viewer=service.Viewer("staff", STAFF_USER))
        self.assertEqual([r["reference"] for r in data["rows"]], [self.mine_ref])
        self.assertEqual(data["total"], 1)
        self.assertEqual([s["name"] for s in data["staff_options"]], ["Sam"])

    def test_calendar_day_and_week_show_only_their_own_column(self):
        day_url = f"?date=2027-03-{MON8:02d}"
        for url in (day_url, day_url + f"&staff={self.s2}", day_url + "&view=week",
                    day_url + f"&view=week&staff={self.s2}"):
            page = self.html(self.get(url))
            self.assertIn(self.mine_id, page, url)               # the calendar links by booking id
            self.assertNotIn(self.theirs_id, page, url)
            self.assertNotIn("Brian", page, url)
            self.assertNotIn("Tina", page, url)
            self.assertNotIn('<option value="">All specialists</option>', page, url)

    def test_detail_and_every_get_for_someone_elses_booking_is_a_404(self):
        for path in (f"/{self.theirs_id}", f"/{self.theirs_id}/cancel",
                     f"/{self.theirs_id}/reschedule"):
            self.assertEqual(self.get(path).status_code, 404, path)
        for path in (f"/{self.mine_id}", f"/{self.mine_id}/cancel", f"/{self.mine_id}/reschedule"):
            self.assertEqual(self.get(path).status_code, 200, path)

    def test_every_action_on_someone_elses_booking_is_a_404_and_changes_nothing(self):
        before = self.state(self.theirs_id)
        version = before[1]
        events_before = self.event_count(self.theirs_id)
        attempts = [("status", {"status": "confirmed", "version": version}),
                    ("note", {"notes": "hello", "version": version}),
                    ("cancel", {"reason": "no", "version": version}),
                    ("reschedule", {"slot": f"{at(MON8, 14).isoformat()}|{self.s2}",
                                    "version": version}),
                    ("reschedule", {"slot": f"{at(MON8, 14).isoformat()}|{self.s1}",
                                    "version": version})]
        for action, form in attempts:
            response = self.post(f"/{self.theirs_id}/{action}", **form)
            self.assertEqual(response.status_code, 404, action)
        self.assertEqual(self.state(self.theirs_id), before)
        self.assertEqual(self.event_count(self.theirs_id), events_before)

    def test_a_status_change_on_someone_elses_booking_after_start_is_still_a_404(self):
        self.now = at(MON8, 15)
        self.assertEqual(self.post(f"/{self.theirs_id}/status", status="completed").status_code, 404)
        self.assertEqual(self.state(self.theirs_id)[0], "confirmed")

    def test_the_service_layer_refuses_without_any_template_or_route(self):
        viewer = service.Viewer("staff", STAFF_USER)
        for call in (
            lambda: service.booking_detail(self.settings, T1, self.theirs_id, "staff", now=NOW,
                                           user_id=STAFF_USER),
            lambda: service.cancel_booking(self.settings, STAFF_USER, T1, "staff", self.theirs_id,
                                           {}, now=NOW),
            lambda: service.set_booking_status(self.settings, STAFF_USER, T1, "staff",
                                               self.theirs_id, {"status": "confirmed"}, now=NOW),
            lambda: service.save_booking_note(self.settings, STAFF_USER, T1, "staff",
                                              self.theirs_id, {"notes": "x"}),
            lambda: service.reschedule_booking(
                self.settings, STAFF_USER, T1, "staff", self.theirs_id,
                {"slot": f"{at(MON8, 14).isoformat()}|"}, now=NOW),
        ):
            with self.assertRaises(ServiceError) as caught:
                call()
            self.assertEqual(caught.exception.status, 404)
        self.assertEqual(service.booking_detail(self.settings, T1, self.mine_id, "staff", now=NOW,
                                                user_id=STAFF_USER)["booking"]["reference"],
                         self.mine_ref)
        self.assertIsNotNone(viewer)

    def test_a_staff_call_that_omits_the_user_id_fails_closed(self):
        with self.assertRaises(ServiceError) as caught:
            service.booking_detail(self.settings, T1, self.theirs_id, "staff", now=NOW)
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(ServiceError) as caught:
            service.booking_detail(self.settings, T1, self.mine_id, "staff", now=NOW)
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(service.booking_detail(self.settings, T1, self.mine_id, "owner",
                                                now=NOW)["booking"]["reference"], self.mine_ref)

    def test_they_can_still_act_on_their_own_bookings(self):
        version = self.state(self.mine_id)[1]
        self.assertEqual(self.post(f"/{self.mine_id}/note", notes="mine", version=version)
                         .status_code, 302)
        self.assertEqual(self.state(self.mine_id)[2], "mine")
        self.assertEqual(self.post(f"/{self.mine_id}/reschedule",
                                   slot=f"{at(MON8, 14).isoformat()}|{self.s1}").status_code, 302)
        self.assertEqual(self.state(self.mine_id)[3], at(MON8, 14))

    def test_they_cannot_move_their_own_booking_into_someone_elses_calendar(self):
        response = self.post(f"/{self.mine_id}/reschedule",
                             slot=f"{at(MON8, 14).isoformat()}|{self.s2}")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(str(self.state(self.mine_id)[4]), self.s1)

    def test_new_booking_offers_only_themselves_and_books_into_their_calendar(self):
        page = self.html(self.get(f"/new?service_id={self.sid}&date=2027-03-{MON8:02d}"))
        self.assertIn("Sam", page)
        self.assertNotIn("Tina", page)
        self.assertNotIn("First available", page)
        slot = at(MON8, 15)
        self.assertIn(slot.isoformat(), page)
        # "Any specialist" (no staff in the form) is still themselves.
        form = self.new_form(slot, staff_id="")
        form["slot"] = f"{slot.isoformat()}|"
        created = self.post("/new", **form)
        self.assertEqual(created.status_code, 302)
        booking_id = created.headers["Location"].rsplit("/", 1)[1]
        self.assertEqual(str(self.state(booking_id)[4]), self.s1)

    def test_new_booking_for_another_specialist_is_refused(self):
        before = self.bookings_count()
        response = self.post("/new", **self.new_form(at(MON8, 15), staff_id=self.s2))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.bookings_count(), before)
        walk = self.post("/new", **self.new_form(None, staff_id=self.s2), action="walkin")
        self.assertEqual(walk.status_code, 403)
        self.assertEqual(self.bookings_count(), before)

    def test_the_cards_on_other_pages_follow_the_rule(self):
        viewer = service.Viewer("staff", STAFF_USER)
        today = service.todays_bookings(self.settings, T1, now=at(MON8, 8), viewer=viewer)
        self.assertEqual([x["reference"] for x in today["bookings"]], [self.mine_ref])
        self.assertEqual(today["count"], 1)
        card = service.customer_bookings(self.settings, T1, self.customer, now=NOW, viewer=viewer)
        self.assertEqual([x["reference"] for x in card["upcoming"]], [self.mine_ref])
        nxt = service.next_booking_for_customer(self.settings, T1, self.customer, now=NOW,
                                                viewer=viewer)
        self.assertEqual(nxt["reference"], self.mine_ref)
        # The customer page renders the same way through the real route.
        page = self.html(self.client.get(f"/t/{T1}/enquiries/{self.customer}"))
        self.assertNotIn(self.theirs_ref, page)

    def test_owners_are_unaffected(self):
        self.login(OWNER_USER)
        page = self.html(self.get("/list?from="))
        self.assertIn(self.mine_ref, page)
        self.assertIn(self.theirs_ref, page)
        self.assertEqual(self.get(f"/{self.theirs_id}").status_code, 200)
        self.assertEqual(self.post(f"/{self.theirs_id}/note", notes="owner").status_code, 302)
        day = self.html(self.get(f"?date=2027-03-{MON8:02d}"))
        self.assertIn("Tina", day)
        owner_view = service.list_page(self.settings, T1, {"from": ""}, now=NOW,
                                       viewer=service.Viewer("owner", OWNER_USER))
        self.assertEqual(owner_view["total"], 2)


# ===========================================================================================
class NoProfileTests(OwnCalendarCase):
    def setUp(self):
        super().setUp()
        self.link_staff_login(None)
        self.rule(True)
        self.login(STAFF_USER)

    def test_they_see_no_bookings_and_a_plain_note(self):
        for url in (f"?date=2027-03-{MON8:02d}", f"?date=2027-03-{MON8:02d}&view=week", "/list?from="):
            page = self.html(self.get(url))
            self.assertIn("not linked to a staff profile", page, url)
            self.assertNotIn(self.mine_ref, page, url)
            self.assertNotIn(self.theirs_ref, page, url)
            self.assertNotIn(self.mine_id, page, url)
            self.assertNotIn(self.theirs_id, page, url)
            self.assertNotIn("Tina", page, url)

    def test_every_booking_id_is_a_404_for_them(self):
        for booking_id in (self.mine_id, self.theirs_id):
            self.assertEqual(self.get(f"/{booking_id}").status_code, 404)
            self.assertEqual(self.post(f"/{booking_id}/note", notes="x").status_code, 404)
            self.assertEqual(self.post(f"/{booking_id}/cancel").status_code, 404)

    def test_they_cannot_create_bookings_and_see_the_note_on_the_form(self):
        page = self.html(self.get(f"/new?service_id={self.sid}"))
        self.assertIn("not linked to a staff profile", page)
        before = self.bookings_count()
        response = self.post("/new", **self.new_form(at(MON8, 15), staff_id=""))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.bookings_count(), before)

    def test_the_cards_are_empty(self):
        viewer = service.Viewer("staff", STAFF_USER)
        self.assertEqual(service.todays_bookings(self.settings, T1, now=at(MON8, 8),
                                                 viewer=viewer)["count"], 0)
        self.assertEqual(service.customer_bookings(self.settings, T1, self.customer, now=NOW,
                                                   viewer=viewer)["upcoming"], [])
        self.assertIsNone(service.next_booking_for_customer(self.settings, T1, self.customer,
                                                            now=NOW, viewer=viewer))

    def test_an_unknown_role_is_treated_as_staff_not_owner(self):
        viewer = service.Viewer("manager", STAFF_USER)
        data = service.list_page(self.settings, T1, {"from": ""}, now=NOW, viewer=viewer)
        self.assertEqual((data["rows"], data["total"]), ([], 0))
