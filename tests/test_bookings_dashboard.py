"""Bookings Phase 2a: the setup screens (enable switch, navigation, Services, Team and hours,
Time off, Settings) through the real Flask routes, services, RLS and database triggers.

Runs against the local test database as the real ``app_backend`` role. Everything is fictional
(names, +2547000000xx numbers); no message is ever sent, and the tests assert that.
"""

from __future__ import annotations

import re
import time as time_module
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.routes import tenant_dashboard
from platform_admin.services import bookings as admin_bookings
from platform_admin.services.validation import ServiceError
from saas import bookings as b
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_ONE_OWNER_USER_ID,
    TENANT_ONE_STAFF_USER_ID,
    TENANT_TWO_ID,
    TENANT_TWO_OWNER_USER_ID,
    OUTSIDER_USER_ID,
    app_backend_test_url,
)
from tests.test_bookings_db import MON8, NOW, SECRET, BookingsDbCase, _jsonb, at, superuser

T1, T2 = TENANT_ONE_ID, TENANT_TWO_ID
ROLES = {(TENANT_ONE_OWNER_USER_ID, T1): "owner", (TENANT_ONE_STAFF_USER_ID, T1): "staff",
         (TENANT_TWO_OWNER_USER_ID, T2): "owner"}
CSRF = "test-csrf"


class DashboardCase(BookingsDbCase):
    """Tenant one (Cindy Bakes seed): bookings on, model ``services``, two specialists."""

    def setUp(self):
        super().setUp()
        self.set_model("services")
        self.addCleanup(self._cleanup_dashboard)
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False,
                                 app_database_url=app_backend_test_url(),
                                 platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never")
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()
        membership = patch("platform_admin.authz.tenant_membership.membership_for",
                           side_effect=lambda user, tenant, url=None:
                           {"role": ROLES[(user, tenant)]} if (user, tenant) in ROLES else None)
        membership.start()
        self.addCleanup(membership.stop)
        # Nothing in these screens may send a WhatsApp message (Phase 3 owns sending).
        self.sends = [patch("platform_admin.services.outbound_dispatch.dispatch_reply"),
                      patch("platform_admin.services.whatsapp._open_json")]
        self.send_mocks = [p.start() for p in self.sends]
        for p in self.sends:
            self.addCleanup(p.stop)
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()
        self.addCleanup(tenant_dashboard._BOOKINGS_NAV_CACHE.clear)
        self.login(TENANT_ONE_OWNER_USER_ID)
        self.base = f"/t/{T1}/bookings"

    # -- plumbing ----------------------------------------------------------------------
    def slots(self, staff="s1"):
        from datetime import date
        staff_id = {"s1": self.s1, "s2": self.s2}[staff]
        return self.call(b.get_availability, self.sid, date(2027, 3, MON8), date(2027, 3, MON8),
                         staff_id, now=NOW, secret=SECRET)

    def login(self, user_id):
        with self.client.session_transaction() as session:
            session.update(t_user_id=user_id, t_email="user@localhost", t_exp=time_module.time() + 600,
                           csrf_token=CSRF)

    def post(self, path, tenant=T1, **form):
        return self.client.post(f"/t/{tenant}/bookings{path}", data={"csrf_token": CSRF, **form})

    def get(self, path, tenant=T1):
        return self.client.get(f"/t/{tenant}/bookings{path}")

    def html(self, response):
        return response.get_data(as_text=True)

    def set_model(self, model, tenant=T1):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set configuration = "
                        "jsonb_set(configuration, '{business_model}', %s) where tenant_id = %s",
                        (_jsonb(model), tenant))
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()

    def config(self, tenant=T1):
        return self.rows("select configuration from public.tenant_settings where tenant_id = %s",
                         (tenant,))[0][0]

    def audit_actions(self, tenant=T1):
        return [r[0] for r in self.rows(
            "select action from public.audit_log where tenant_id = %s and action like 'bookings.%%' "
            "order by id", (tenant,))]

    def _cleanup_dashboard(self):
        with superuser() as cur:
            self._wipe(cur)                      # services reference the products created below
            cur.execute("delete from public.audit_log where action like 'bookings.%'")
            cur.execute("delete from public.products where name like 'Dashboard Test %'")
            cur.execute("update public.tenant_settings set configuration = configuration - 'business_model' "
                        "where tenant_id = %s", (T2,))

    def create_service(self, **override):
        form = {"name": f"Colour {uuid.uuid4().hex[:6]}", "duration_minutes": "90",
                "buffer_after_minutes": "10", "price": "3500.00", "category": "Hair",
                "description": "Full colour", "sort_order": "0", **override}
        response = self.post("/services/new", **form)
        self.assertEqual(response.status_code, 302, self.html(response)[:400])
        return response.headers["Location"].rsplit("/", 1)[1]

    def new_staff(self, name="Zawadi Test", **override):
        response = self.post("/team/new", display_name=name, **override)
        self.assertEqual(response.status_code, 302, self.html(response)[:400])
        return response.headers["Location"].rsplit("/", 1)[1]


# ===========================================================================================
class NavigationAndGateTests(DashboardCase):
    PAGE = f"/t/{T1}/automations"          # any shell page renders the navigation

    def nav(self):
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()
        return self.html(self.client.get(self.PAGE))

    def test_services_model_shows_bookings_and_hides_catalogue_and_quotations(self):
        page = self.nav()
        sidebar, tabbar = page.split('class="tabbar"')
        self.assertIn(f'href="/t/{T1}/bookings"', sidebar)
        self.assertNotIn(f'href="/t/{T1}/catalogue"', sidebar)
        self.assertNotIn(f'href="/t/{T1}/quotations"', sidebar)
        # the phone bottom bar swaps Catalogue for Bookings
        self.assertIn(f'href="/t/{T1}/bookings"', tabbar)
        self.assertNotIn(f'href="/t/{T1}/catalogue"', tabbar)
        self.assertIn("#i-calendar", page)

    def test_hybrid_shows_everything(self):
        self.set_model("hybrid")
        page = self.nav()
        self.assertIn(f'href="/t/{T1}/bookings"', page)
        self.assertIn(f'href="/t/{T1}/catalogue"', page)
        self.assertIn(f'href="/t/{T1}/quotations"', page)

    def test_products_model_or_flag_off_changes_nothing_for_the_tenant(self):
        # T1033: a products business (flag on or off) sees nothing of Bookings. A services or hybrid
        # business with the flag off now sees Bookings, for setup (see test_t1033_setup_while_off).
        baseline = None
        for label, setup in (("products", lambda: self.set_model("products")),
                             ("products flag off", lambda: (self.set_model("products"),
                                                            self.set_config(enabled=False)))):
            setup()
            page = self.nav()
            with self.subTest(label):
                self.assertNotIn("/bookings", page)
                self.assertIn(f'href="/t/{T1}/catalogue"', page)
                self.assertIn(f'href="/t/{T1}/quotations"', page)
            baseline = baseline or page
        self.assertEqual(self.config()["bookings"]["enabled"], False)

    def test_a_services_business_with_the_flag_off_sees_bookings_for_setup_and_keeps_catalogue(self):
        self.set_config(enabled=False)
        page = self.nav()
        self.assertIn(f'href="/t/{T1}/bookings"', page)
        self.assertIn(f'href="/t/{T1}/catalogue"', page)
        self.assertIn(f'href="/t/{T1}/quotations"', page)

    def test_every_route_is_a_404_when_off(self):
        sid, staff, entry = self.sid, self.s1, str(uuid.uuid4())
        gets = ["", "/services", "/services/new", f"/services/{sid}", "/team", "/team/new",
                f"/team/{staff}", "/settings", f"/time-off/{entry}"]
        posts = ["/services/new", f"/services/{sid}", f"/services/{sid}/archive",
                 f"/services/{sid}/staff", "/team/new", f"/team/{staff}",
                 f"/team/{staff}/deactivate", f"/team/{staff}/hours", f"/team/{staff}/time-off",
                 "/closures", f"/time-off/{entry}", "/settings"]
        # T1033: with a services or hybrid model the setup routes stay open while the flag is off
        # (test_t1033_setup_while_off); only a products business is a 404 everywhere.
        for label, setup in (("products", lambda: self.set_model("products")),
                             ("products flag off", lambda: (self.set_model("products"),
                                                            self.set_config(enabled=False))),
                             ("products flag missing", lambda: self.set_model("products"))):
            setup()
            if label == "products flag missing":
                with superuser() as cur:
                    cur.execute("update public.tenant_settings set configuration = configuration - 'bookings' "
                                "where tenant_id = %s", (T1,))
            for path in gets:
                with self.subTest(label=label, get=path):
                    self.assertEqual(self.get(path).status_code, 404)
            for path in posts:
                with self.subTest(label=label, post=path):
                    self.assertEqual(self.post(path, name="x").status_code, 404)
        self.assertEqual(self.rows("select count(*) from public.booking_services where tenant_id = %s",
                                   (T1,)), [(1,)])      # nothing was created

    def test_staff_get_404_not_403_on_owner_only_routes_when_off(self):
        """The gate runs before the role check: a disabled feature is a 404 for staff too."""
        self.login(TENANT_ONE_STAFF_USER_ID)
        sid, staff = self.sid, self.s1
        gets = ["/services/new", "/team/new", "/settings"]
        posts = ["/services/new", f"/services/{sid}", f"/services/{sid}/archive",
                 f"/services/{sid}/staff", "/team/new", f"/team/{staff}",
                 f"/team/{staff}/deactivate", f"/team/{staff}/hours", "/closures", "/settings"]
        for label, setup in (("products", lambda: self.set_model("products")),
                             ("products flag off", lambda: (self.set_model("products"),
                                                            self.set_config(enabled=False)))):
            setup()
            for path in gets:
                with self.subTest(label=label, get=path):
                    self.assertEqual(self.get(path).status_code, 404)
            for path in posts:
                with self.subTest(label=label, post=path):
                    self.assertEqual(self.post(path, name="x").status_code, 404)

    def test_services_phone_bar_has_no_quotes_tab(self):
        tabbar = self.nav().split('class="tabbar"')[1]
        self.assertNotIn(f'href="/t/{T1}/quotations"', tabbar)
        self.set_model("hybrid")
        # The phone bar is Chats, Bookings (or Catalogue without bookings), Customers, More.
        # Everything else is reached from the More menu.
        sidebar, tabbar = self.nav().split('class="tabbar"')
        self.assertIn(f'href="/t/{T1}/bookings"', tabbar)       # UI-3: a business that uses bookings
        self.assertNotIn(f'href="/t/{T1}/catalogue"', tabbar)
        self.assertNotIn(f'href="/t/{T1}/quotations"', tabbar)
        for path in ("catalogue", "quotations"):
            self.assertIn(f'href="/t/{T1}/{path}"', sidebar)

    def test_a_signed_out_or_foreign_user_never_reaches_the_flag_check(self):
        self.login(OUTSIDER_USER_ID)
        self.assertEqual(self.get("/services").status_code, 403)

    def test_post_without_csrf_is_refused(self):
        response = self.client.post(f"{self.base}/services/new", data={"name": "x"})
        self.assertEqual(response.status_code, 400)


# ===========================================================================================
class ServicesTests(DashboardCase):
    def test_owner_creates_edits_archives_and_restores(self):
        service_id = self.create_service(name="Braids", min_notice_minutes="120", max_advance_days="30")
        row = self.rows("select name, duration_minutes, buffer_after_minutes, price, min_notice_minutes, "
                        "max_advance_days, is_active, tenant_id::text from public.booking_services "
                        "where id = %s", (service_id,))[0]
        self.assertEqual(row[:7], ("Braids", 90, 10, 3500, 120, 30, True))
        self.assertEqual(row[7], T1)
        edited = self.post(f"/services/{service_id}", name="Braids long", duration_minutes="120",
                           buffer_after_minutes="0", price="", min_notice_minutes="",
                           max_advance_days="", category="", description="")
        self.assertEqual(edited.status_code, 302)
        row = self.rows("select name, duration_minutes, price, min_notice_minutes from "
                        "public.booking_services where id = %s", (service_id,))[0]
        self.assertEqual(row, ("Braids long", 120, None, None))
        self.assertEqual(self.post(f"/services/{service_id}/archive").status_code, 302)
        page = self.html(self.get("/services"))
        self.assertLess(page.index("Haircut"), page.index("Braids long"))     # active before archived
        self.assertIn("Archived", page)
        self.assertEqual(self.rows("select is_active from public.booking_services where id = %s",
                                   (service_id,)), [(False,)])
        self.assertEqual(self.post(f"/services/{service_id}/restore").status_code, 302)
        self.assertEqual(self.rows("select is_active from public.booking_services where id = %s",
                                   (service_id,)), [(True,)])
        # there is no delete route
        self.assertIn(self.post(f"/services/{service_id}/delete").status_code, (404, 405))
        self.assertEqual(self.audit_actions(),
                         ["bookings.service_created", "bookings.service_updated",
                          "bookings.service_archived", "bookings.service_activated"])

    def test_validation_errors_are_form_errors_not_500s(self):
        for override, text in (({"duration_minutes": "2"}, "Duration"),
                               ({"duration_minutes": "9000"}, "Duration"),
                               ({"name": " "}, "Service name"),
                               ({"price": "abc"}, "Price"),
                               ({"min_notice_minutes": "99999999"}, "Minimum notice"),
                               ({"max_advance_days": "0"}, "Maximum days"),
                               ({"name": "haircut"}, "already exists")):
            with self.subTest(override=override):
                response = self.post("/services/new", **{"name": "Ok name", "duration_minutes": "30",
                                                         **override})
                self.assertIn(response.status_code, (400, 409))
                self.assertIn(text, self.html(response))
        self.assertEqual(self.rows("select count(*) from public.booking_services where tenant_id = %s",
                                   (T1,)), [(1,)])

    def test_form_keeps_the_typed_values_on_error(self):
        response = self.post("/services/new", name="Kept name", duration_minutes="1")
        self.assertEqual(response.status_code, 400)
        self.assertIn('value="Kept name"', self.html(response))

    def test_assign_staff_with_overrides_and_a_form_without_listed_rows_removes_nothing(self):
        response = self.post(f"/services/{self.sid}/staff", **{
            f"duration_{self.s1}": "45", f"price_{self.s1}": "2500.00",
            f"duration_{self.s2}": "", f"price_{self.s2}": ""})
        self.assertEqual(response.status_code, 302)
        rows = dict(((str(r["id"]), (r["duration_minutes"], r["price"]))
                     for r in self.call(b.list_service_staff, self.sid)))
        self.assertEqual(rows[self.s1], (45, 2500))
        self.assertEqual(rows[self.s2], (None, None))
        # a new specialist can be assigned with the checkbox; existing assignments stay
        new_staff = self.new_staff()
        self.post(f"/services/{self.sid}/staff", assign=new_staff, **{f"duration_{new_staff}": "20"})
        assigned = [str(r["id"]) for r in self.call(b.list_service_staff, self.sid) if r["assigned"]]
        self.assertEqual(set(assigned), {self.s1, self.s2, new_staff})
        self.post(f"/services/{self.sid}/staff")          # an empty submit removes nothing
        assigned = [str(r["id"]) for r in self.call(b.list_service_staff, self.sid) if r["assigned"]]
        self.assertEqual(set(assigned), {self.s1, self.s2, new_staff})
        bad = self.post(f"/services/{self.sid}/staff", **{f"duration_{self.s1}": "3"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("Duration", self.html(bad))
        self.assertIn("bookings.staff_assigned", self.audit_actions())

    def test_unticking_a_specialist_removes_only_that_assignment(self):
        self.post(f"/services/{self.sid}/staff", **{f"duration_{self.s1}": "45", f"price_{self.s1}": "2500.00",
                                                     f"duration_{self.s2}": "30", f"price_{self.s2}": ""})
        booking = self.book(at(MON8, 10), staff="s1")
        page = self.html(self.get(f"/services/{self.sid}"))
        self.assertEqual(len(re.findall(r'name="assign" value="[0-9a-f-]+" +checked', page)), 2)
        self.assertNotIn("cannot be removed", page)
        # s1 is unticked (still listed), s2 stays ticked with its overrides
        response = self.post(f"/services/{self.sid}/staff", listed=[self.s1, self.s2], assign=self.s2,
                             **{f"duration_{self.s1}": "45", f"price_{self.s1}": "2500.00",
                                f"duration_{self.s2}": "30", f"price_{self.s2}": ""})
        self.assertEqual(response.status_code, 302)
        rows = {str(r["id"]): r for r in self.call(b.list_service_staff, self.sid)}
        self.assertFalse(rows[self.s1]["assigned"])
        self.assertTrue(rows[self.s2]["assigned"])
        self.assertEqual(rows[self.s2]["duration_minutes"], 30)
        self.assertEqual(self.call(b.get_booking, str(booking["id"]))["staff_id"].__str__(), self.s1)
        self.assertEqual(self.slots("s1"), [])
        self.assertEqual(self.audit_actions().count("bookings.staff_unassigned"), 1)
        detail = self.rows("select metadata from public.audit_log where action = 'bookings.staff_unassigned'")
        self.assertEqual(detail[0][0]["staff_ids"], [self.s1])
        # an unassigned active specialist is offered as unticked and can be ticked again
        page = self.html(self.get(f"/services/{self.sid}"))
        self.assertEqual(len(re.findall(r'name="assign" value="[0-9a-f-]+" +checked', page)), 1)
        self.post(f"/services/{self.sid}/staff", assign=self.s1)
        self.assertTrue({str(r["id"]): r for r in self.call(b.list_service_staff, self.sid)}[self.s1]["assigned"])

    def test_unticking_everyone_and_inactive_specialists(self):
        self.call(b.set_staff_active, self.s2, False)
        page = self.html(self.get(f"/services/{self.sid}"))
        self.assertIn(f'value="{self.s2}"', page)          # assigned + inactive stays listed
        self.post(f"/services/{self.sid}/staff", listed=[self.s1, self.s2])
        self.assertEqual([r for r in self.call(b.list_service_staff, self.sid) if r["assigned"]], [])

    def test_staff_cannot_change_assignments(self):
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.post(f"/services/{self.sid}/staff", listed=[self.s1]).status_code, 403)
        self.assertEqual(len([r for r in self.call(b.list_service_staff, self.sid) if r["assigned"]]), 2)

    def test_hybrid_links_a_product_of_the_tenant_only(self):
        self.set_model("hybrid")
        with superuser() as cur:
            cur.execute("insert into public.products (tenant_id, name) values (%s, %s), (%s, %s) "
                        "returning id", (T1, "Dashboard Test Shampoo", T2, "Dashboard Test Foreign"))
            mine, foreign = [str(r[0]) for r in cur.fetchall()]
        page = self.html(self.get("/services/new"))
        self.assertIn("Dashboard Test Shampoo", page)
        self.assertNotIn("Dashboard Test Foreign", page)
        service_id = self.create_service(product_id=mine)
        self.assertEqual(self.rows("select product_id::text from public.booking_services where id = %s",
                                   (service_id,)), [(mine,)])
        refused = self.post("/services/new", name="Leaky", duration_minutes="30", product_id=foreign)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.rows("select count(*) from public.booking_services where name = 'Leaky'"),
                         [(0,)])
        # services-only businesses do not see the product link at all
        self.set_model("services")
        self.assertNotIn("Linked product", self.html(self.get("/services/new")))
        # a crafted POST cannot link a product either (create and update)
        crafted = self.post("/services/new", name="Crafted", duration_minutes="30", product_id=mine)
        self.assertEqual(crafted.status_code, 400)
        self.assertEqual(self.rows("select count(*) from public.booking_services where name = 'Crafted'"),
                         [(0,)])
        edit = self.post(f"/services/{service_id}", name="Colour", duration_minutes="30",
                         product_id=str(uuid.uuid4()))
        self.assertEqual(edit.status_code, 400)
        self.assertEqual(self.rows("select product_id::text from public.booking_services where id = %s",
                                   (service_id,)), [(mine,)])


# ===========================================================================================
class TeamTests(DashboardCase):
    def test_owner_creates_and_edits_a_specialist_and_alerts_toggle_is_hidden(self):
        staff_id = self.new_staff("Neema Test", wa_number="+254 700-000-011",
                                  user_id=TENANT_ONE_STAFF_USER_ID, sort_order="3")
        row = self.rows("select display_name, wa_number, user_id::text, sort_order, receives_alerts, "
                        "wa_verified_number from public.booking_staff where id = %s", (staff_id,))[0]
        self.assertEqual(row, ("Neema Test", "+254700000011", TENANT_ONE_STAFF_USER_ID, 3, False, None))
        page = self.html(self.get(f"/team/{staff_id}"))
        self.assertIn("Not verified", page)
        # Phase 3b: an unverified number gets the VERIFY instructions; the alerts switch
        # appears only once the number is verified.
        self.assertNotIn("receives_alerts", page)
        self.assertIn("VERIFY", page)
        self.assertIn("Neema Test", self.html(self.get("/team")))
        self.assertEqual(self.post(f"/team/{staff_id}/deactivate").status_code, 302)
        self.assertEqual(self.rows("select is_active from public.booking_staff where id = %s",
                                   (staff_id,)), [(False,)])
        self.assertEqual(self.post(f"/team/{staff_id}/activate").status_code, 302)
        for send in self.send_mocks:
            send.assert_not_called()

    def test_editing_the_number_clears_verification_through_the_database_guard(self):
        staff_id = self.new_staff("Verified Test", wa_number="+254700000021")
        with superuser() as cur:
            cur.execute("update public.booking_staff set wa_verified_number = wa_number, "
                        "wa_verified_at = now(), receives_alerts = true where id = %s", (staff_id,))
        page = self.html(self.get(f"/team/{staff_id}"))
        self.assertIn("Verified", page)
        # same number again: still verified
        self.post(f"/team/{staff_id}", display_name="Verified Test Renamed", wa_number="+254700000021")
        self.assertEqual(self.rows("select wa_verified_number is not null from public.booking_staff "
                                   "where id = %s", (staff_id,)), [(True,)])
        # a different number: the trigger clears verification and alerts
        self.post(f"/team/{staff_id}", display_name="Verified Test", wa_number="+254700000022")
        row = self.rows("select wa_number, wa_verified_number, wa_verified_at, receives_alerts "
                        "from public.booking_staff where id = %s", (staff_id,))[0]
        self.assertEqual(row, ("+254700000022", None, None, False))
        self.assertIn("Not verified", self.html(self.get(f"/team/{staff_id}")))
        # the audit says the number changed, never what it is
        meta = self.rows("select metadata::text from public.audit_log where action = "
                         "'bookings.staff_updated' and tenant_id = %s", (T1,))
        self.assertTrue(any('"number_changed": true' in m[0] for m in meta))
        self.assertFalse(any("+2547" in m[0] for m in meta))
        for send in self.send_mocks:
            send.assert_not_called()

    def test_validation_and_foreign_links_are_form_errors(self):
        for override, status, text in (({"wa_number": "0700000001"}, 400, "international format"),
                                       ({"wa_number": "+12"}, 400, "international format"),
                                       ({"display_name": " "}, 400, "Name"),
                                       ({"user_id": OUTSIDER_USER_ID}, 400, "not valid"),
                                       ({"user_id": "nope"}, 400, "valid")):
            with self.subTest(override=override):
                response = self.post("/team/new", **{"display_name": "Bad Test", **override})
                self.assertEqual(response.status_code, status)
                self.assertIn(text, self.html(response))
        linked = self.new_staff("Linked Test", user_id=TENANT_ONE_STAFF_USER_ID)
        again = self.post("/team/new", display_name="Second Link", user_id=TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(again.status_code, 409)
        self.assertIn("already linked", self.html(again))
        self.assertTrue(linked)

    def test_split_shift_saves_in_one_transaction_and_overlap_is_a_form_error(self):
        staff_id = self.new_staff("Hours Test")
        split = {f"start_{d}": ["09:00", "14:00", ""] for d in range(1, 6)}
        split.update({f"end_{d}": ["13:00", "18:00", ""] for d in range(1, 6)})
        response = self.post(f"/team/{staff_id}/hours", **split)
        self.assertEqual(response.status_code, 302, self.html(response)[:300])
        rows = self.rows("select weekday, start_time::text, end_time::text, effective_from from "
                         "public.booking_working_hours where staff_id = %s order by weekday, start_time",
                         (staff_id,))
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[:2], [(1, "09:00:00", "13:00:00", None), (1, "14:00:00", "18:00:00", None)])
        page = self.html(self.get(f"/team/{staff_id}"))
        self.assertIn('value="14:00"', page)
        self.assertLess(page.index('value="14:00"'), page.index("more-hours"))  # a saved shift is never folded away
        # overlapping intervals: friendly error, the stored schedule is untouched
        overlap = {"effective_from": (datetime.now() + timedelta(days=30)).date().isoformat(),
                   "start_1": ["09:00", "11:00"], "end_1": ["12:00", "14:00"]}
        response = self.post(f"/team/{staff_id}/hours", **overlap)
        self.assertEqual(response.status_code, 400)
        self.assertIn("overlap", self.html(response).lower())
        self.assertIn('value="11:00"', self.html(response))          # the typed rows come back
        gap = self.html(self.post(f"/team/{staff_id}/hours", start_1=["", ""], end_1=["", "14:00"]))
        self.assertLess(gap.index('value="14:00"'), gap.index("more-hours"))
        self.assertEqual(self.rows("select count(*) from public.booking_working_hours "
                                   "where staff_id = %s", (staff_id,)), [(10,)])
        self.assertEqual(self.rows("select count(*) from public.booking_working_hours where "
                                   "staff_id = %s and effective_to is not null", (staff_id,)), [(0,)])
        # half a row, and a second open-ended schedule without a start date
        half = self.post(f"/team/{staff_id}/hours", start_1=["09:00"], end_1=[""])
        self.assertEqual(half.status_code, 400)
        no_date = self.post(f"/team/{staff_id}/hours", start_1=["09:00"], end_1=["12:00"])
        self.assertEqual(no_date.status_code, 400)
        self.assertIn("start date", self.html(no_date).lower())

    def test_a_new_schedule_closes_the_old_one_the_day_before(self):
        staff_id = self.new_staff("Change Test")
        self.post(f"/team/{staff_id}/hours", start_1=["09:00"], end_1=["17:00"])
        start = (datetime.now(timezone.utc) + timedelta(days=14)).date()
        ok = self.post(f"/team/{staff_id}/hours", effective_from=start.isoformat(),
                       start_1=["10:00"], end_1=["16:00"])
        self.assertEqual(ok.status_code, 302)
        rows = self.rows("select start_time::text, effective_from, effective_to from "
                         "public.booking_working_hours where staff_id = %s order by start_time", (staff_id,))
        self.assertEqual(rows, [("09:00:00", None, start - timedelta(days=1)),
                                ("10:00:00", start, None)])
        # an upcoming schedule is announced on the page
        self.assertIn(start.isoformat(), self.html(self.get(f"/team/{staff_id}")))
        self.assertIn("bookings.schedule_saved", self.audit_actions())


# ===========================================================================================
class TimeOffTests(DashboardCase):
    def entry(self, **kw):
        form = {"start_date": "2027-04-01", "end_date": "2027-04-03", "all_day": "1",
                "kind": "leave", "reason": "Family visit", **kw}
        return form

    def test_owner_adds_and_edits_all_day_time_off_in_the_tenant_timezone(self):
        response = self.post(f"/team/{self.s1}/time-off", **self.entry())
        self.assertEqual(response.status_code, 302)
        start, end, kind, reason = self.rows(
            "select start_at at time zone 'UTC', end_at at time zone 'UTC', kind, reason from "
            "public.booking_time_off where staff_id = %s", (self.s1,))[0]
        # Nairobi is UTC+3: local midnight to midnight, end exclusive (3 days)
        self.assertEqual((start, end), (datetime(2027, 3, 31, 21, 0), datetime(2027, 4, 3, 21, 0)))
        self.assertEqual((kind, reason), ("leave", "Family visit"))
        entry_id = str(self.rows("select id from public.booking_time_off where staff_id = %s",
                                 (self.s1,))[0][0])
        page = self.html(self.get(f"/team/{self.s1}"))
        self.assertIn("all day", page)
        self.assertIn("01 Apr", page)
        edit_page = self.html(self.get(f"/time-off/{entry_id}"))
        self.assertIn('value="2027-04-01"', edit_page)
        self.assertIn('value="2027-04-03"', edit_page)
        self.assertIn("checked", edit_page)
        changed = self.post(f"/time-off/{entry_id}", **self.entry(
            all_day="", start_date="2027-04-02", end_date="2027-04-02", start_time="13:00",
            end_time="15:30", kind="break", reason="Dentist"))
        self.assertEqual(changed.status_code, 302)
        row = self.rows("select start_at at time zone 'UTC', end_at at time zone 'UTC', kind, reason, "
                        "staff_id::text from public.booking_time_off where id = %s", (entry_id,))[0]
        self.assertEqual(row, (datetime(2027, 4, 2, 10, 0), datetime(2027, 4, 2, 12, 30), "break",
                               "Dentist", self.s1))      # the specialist never changes
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where staff_id = %s",
                                   (self.s1,)), [(1,)])
        self.assertIn(self.post(f"/time-off/{entry_id}/delete").status_code, (404, 405))   # only /remove exists
        self.assertEqual(self.audit_actions(),
                         ["bookings.time_off_added", "bookings.time_off_updated"])

    def test_owner_removes_time_off_through_a_confirmation_page(self):
        self.post(f"/team/{self.s1}/time-off", **self.entry(start_date="2027-03-08", end_date="2027-03-08"))
        entry_id = str(self.rows("select id from public.booking_time_off where staff_id = %s",
                                 (self.s1,))[0][0])
        listing = self.html(self.get(f"/team/{self.s1}"))
        self.assertIn(f"/time-off/{entry_id}/remove", listing)
        confirm = self.get(f"/time-off/{entry_id}/remove")           # a normal page, nothing removed
        self.assertEqual(confirm.status_code, 200)
        self.assertIn('method="post"', self.html(confirm))
        self.assertIn("Family visit", self.html(confirm))
        self.assertNotIn("confirm(", self.html(confirm))
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(1,)])
        self.assertEqual(self.client.post(f"/t/{T1}/bookings/time-off/{entry_id}/remove", data={}).status_code,
                         400)                                         # CSRF is enforced
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(1,)])
        response = self.post(f"/time-off/{entry_id}/remove")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(0,)])
        self.assertTrue(self.slots("s1"))                             # bookable again
        self.assertEqual(self.post(f"/time-off/{entry_id}/remove").status_code, 404)
        self.assertEqual(self.audit_actions(), ["bookings.time_off_added", "bookings.time_off_removed"])
        self.assertNotIn("cannot be removed", self.html(self.get(f"/team/{self.s1}")))

    def test_owner_removes_a_closure(self):
        self.post("/closures", start_date="2027-12-25", end_date="2027-12-26", all_day="1", reason="Holiday")
        entry_id = str(self.rows("select id from public.booking_time_off where tenant_id = %s", (T1,))[0][0])
        self.assertIn(f"/time-off/{entry_id}/remove", self.html(self.get("/team")))
        response = self.post(f"/time-off/{entry_id}/remove")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/bookings/team"))
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(0,)])

    def test_staff_remove_only_their_own_time_off(self):
        mine = self.call(b.create_staff, display_name="Staff Login Test", user_id=TENANT_ONE_STAFF_USER_ID)
        other_entry = self.call(b.add_time_off, staff_id=self.s1, start_at=datetime(2027, 5, 1, tzinfo=timezone.utc),
                                end_at=datetime(2027, 5, 2, tzinfo=timezone.utc), kind="leave")
        closure = self.call(b.add_time_off, staff_id=None, start_at=datetime(2027, 5, 5, tzinfo=timezone.utc),
                            end_at=datetime(2027, 5, 6, tzinfo=timezone.utc), kind="closure")
        own = self.call(b.add_time_off, staff_id=str(mine["id"]), start_at=datetime(2027, 5, 8, tzinfo=timezone.utc),
                        end_at=datetime(2027, 5, 9, tzinfo=timezone.utc), kind="leave")
        self.login(TENANT_ONE_STAFF_USER_ID)
        for entry in (other_entry, closure):
            with self.subTest(entry=str(entry["id"])):
                self.assertEqual(self.get(f"/time-off/{entry['id']}/remove").status_code, 403)
                self.assertEqual(self.post(f"/time-off/{entry['id']}/remove").status_code, 403)
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(3,)])
        self.assertNotIn("/remove", self.html(self.get(f"/team/{self.s1}")))
        self.assertIn(f"/time-off/{own['id']}/remove", self.html(self.get(f"/team/{mine['id']}")))
        self.assertEqual(self.get(f"/time-off/{own['id']}/remove").status_code, 200)
        self.assertEqual(self.post(f"/time-off/{own['id']}/remove").status_code, 302)
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(2,)])
        self.assertEqual(self.audit_actions(), ["bookings.time_off_removed"])

    def test_a_staff_login_without_a_profile_cannot_remove(self):
        entry = self.call(b.add_time_off, staff_id=self.s1, start_at=datetime(2027, 5, 1, tzinfo=timezone.utc),
                          end_at=datetime(2027, 5, 2, tzinfo=timezone.utc), kind="leave")
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.post(f"/time-off/{entry['id']}/remove").status_code, 403)
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(1,)])

    def test_removal_is_a_404_when_the_flag_is_off(self):
        entry = self.call(b.add_time_off, staff_id=self.s1, start_at=datetime(2027, 5, 1, tzinfo=timezone.utc),
                          end_at=datetime(2027, 5, 2, tzinfo=timezone.utc), kind="leave")
        self.set_model("products")      # T1033: a services business can still do setup while off
        self.set_config(enabled=False)
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()
        self.assertEqual(self.get(f"/time-off/{entry['id']}/remove").status_code, 404)
        self.assertEqual(self.post(f"/time-off/{entry['id']}/remove").status_code, 404)
        self.assertEqual(self.post(f"/services/{self.sid}/staff", listed=[self.s1]).status_code, 404)
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(1,)])
        self.assertEqual(self.rows("select count(*) from public.booking_service_staff where service_id = %s",
                                   (self.sid,)), [(2,)])

    def test_time_off_blocks_availability(self):
        self.post(f"/team/{self.s1}/time-off", **self.entry(start_date="2027-03-08", end_date="2027-03-08"))
        slots = self.call(b.get_availability, self.sid, datetime(2027, 3, 8).date(),
                          datetime(2027, 3, 8).date(), staff_id=self.s1, now=datetime(2027, 3, 1, tzinfo=timezone.utc))
        self.assertEqual(slots, [])

    def test_validation_errors(self):
        for override, text in (({"start_date": "soon"}, "Start date"),
                               ({"end_date": "2027-03-01"}, "end date"),
                               ({"all_day": "", "start_time": "15:00", "end_time": "14:00",
                                 "end_date": "2027-04-01"}, "after the start"),
                               ({"kind": "closure"}, "Unknown time-off type"),
                               ({"all_day": "", "start_time": "xx"}, "Start time"),
                               ({"reason": "x" * 301}, "Reason")):
            with self.subTest(override=override):
                response = self.post(f"/team/{self.s1}/time-off", **self.entry(**override))
                self.assertEqual(response.status_code, 400)
                self.assertIn(text, self.html(response))
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where tenant_id = %s",
                                   (T1,)), [(0,)])

    def test_owner_manages_tenant_wide_closures(self):
        response = self.post("/closures", start_date="2027-12-25", end_date="2027-12-26", all_day="1",
                             reason="Holiday")
        self.assertEqual(response.status_code, 302)
        row = self.rows("select staff_id, kind, reason from public.booking_time_off where tenant_id = %s",
                        (T1,))[0]
        self.assertEqual(row, (None, "closure", "Holiday"))
        self.assertIn("Holiday", self.html(self.get("/team")))
        entry_id = str(self.rows("select id from public.booking_time_off where tenant_id = %s", (T1,))[0][0])
        self.assertEqual(self.post(f"/time-off/{entry_id}", start_date="2027-12-25", end_date="2027-12-25",
                                   all_day="1", reason="Christmas Day").status_code, 302)
        self.assertEqual(self.rows("select reason, kind, staff_id from public.booking_time_off "
                                   "where id = %s", (entry_id,)), [("Christmas Day", "closure", None)])

    def test_staff_edit_only_their_own_time_off(self):
        mine = self.call(b.create_staff, display_name="Staff Login Test", user_id=TENANT_ONE_STAFF_USER_ID)
        other_entry = self.call(b.add_time_off, staff_id=self.s1, start_at=datetime(2027, 5, 1, tzinfo=timezone.utc),
                                end_at=datetime(2027, 5, 2, tzinfo=timezone.utc), kind="leave")
        closure = self.call(b.add_time_off, staff_id=None, start_at=datetime(2027, 5, 5, tzinfo=timezone.utc),
                            end_at=datetime(2027, 5, 6, tzinfo=timezone.utc), kind="closure")
        self.login(TENANT_ONE_STAFF_USER_ID)
        my_id = str(mine["id"])
        # own: add, then edit
        self.assertEqual(self.post(f"/team/{my_id}/time-off", **self.entry()).status_code, 302)
        own_entry = str(self.rows("select id from public.booking_time_off where staff_id = %s", (my_id,))[0][0])
        self.assertEqual(self.get(f"/time-off/{own_entry}").status_code, 200)
        self.assertEqual(self.post(f"/time-off/{own_entry}", **self.entry(reason="Changed")).status_code, 302)
        self.assertEqual(self.rows("select reason from public.booking_time_off where id = %s",
                                   (own_entry,)), [("Changed",)])
        # others' and closures: refused with 403, nothing changes
        before = self.rows("select id, reason, start_at from public.booking_time_off order by id")
        for method, path, form in (
                ("post", f"/team/{self.s1}/time-off", self.entry()),
                ("get", f"/time-off/{other_entry['id']}", None),
                ("post", f"/time-off/{other_entry['id']}", self.entry(reason="Hacked")),
                ("get", f"/time-off/{closure['id']}", None),
                ("post", f"/time-off/{closure['id']}", self.entry(reason="Hacked")),
                ("post", "/closures", self.entry())):
            with self.subTest(path=path, method=method):
                response = self.get(path) if method == "get" else self.post(path, **form)
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.rows("select id, reason, start_at from public.booking_time_off order by id"),
                         before)
        # the add form is not offered on another specialist's page
        self.assertNotIn("Add time off", self.html(self.get(f"/team/{self.s1}")))
        self.assertIn("Add time off", self.html(self.get(f"/team/{my_id}")))

    def test_a_staff_login_without_a_profile_has_no_time_off_rights(self):
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.post(f"/team/{self.s1}/time-off", **self.entry()).status_code, 403)
        self.assertNotIn("Add time off", self.html(self.get(f"/team/{self.s1}")))
        self.assertEqual(self.rows("select count(*) from public.booking_time_off", ()), [(0,)])


# ===========================================================================================
class SettingsAndPermissionTests(DashboardCase):
    GOOD = {"slot_granularity_minutes": "30", "min_notice_minutes": "120", "max_advance_days": "45",
            "cancellation_cutoff_hours": "6", "approval": "manual"}

    def test_owner_saves_settings_and_they_read_back_through_parse_settings(self):
        page = self.html(self.get("/settings"))
        self.assertIn('name="slot_granularity_minutes"', page)
        self.assertNotIn("reminder_", page)
        response = self.post("/settings", **self.GOOD)
        self.assertEqual(response.status_code, 302)
        parsed = b.parse_settings(self.config(), "Africa/Nairobi")
        self.assertEqual((parsed.slot_granularity_minutes, parsed.min_notice_minutes,
                          parsed.max_advance_days, parsed.cancellation_cutoff_hours, parsed.auto_confirm),
                         (30, 120, 45, 6, False))
        self.assertTrue(parsed.enabled)                           # the flag and model survive
        self.assertEqual(self.config()["business_model"], "services")
        self.assertIn('value="30"', self.html(self.get("/settings")))
        self.post("/settings", **{**self.GOOD, "approval": "auto"})
        self.assertTrue(b.parse_settings(self.config(), None).auto_confirm)
        self.assertEqual(self.audit_actions(), ["bookings.settings_saved"] * 2)

    def test_bounds_are_enforced_with_messages_and_nothing_is_saved(self):
        before = self.config()
        for key, value in (("slot_granularity_minutes", "4"), ("slot_granularity_minutes", "61"),
                           ("min_notice_minutes", "-1"), ("min_notice_minutes", "43201"),
                           ("max_advance_days", "0"), ("max_advance_days", "731"),
                           ("cancellation_cutoff_hours", "721"), ("max_advance_days", ""),
                           ("max_advance_days", "ten"), ("approval", "maybe")):
            with self.subTest(key=key, value=value):
                response = self.post("/settings", **{**self.GOOD, key: value})
                self.assertEqual(response.status_code, 400)
                self.assertIn("flash error", self.html(response))
        self.assertEqual(self.config(), before)
        with self.assertRaises(b.InvalidInput):                    # the core refuses too
            self.call(b.update_settings, {"slot_granularity_minutes": 99})

    def test_staff_do_not_see_colleagues_whatsapp_numbers_but_see_their_own(self):
        other = self.new_staff("Colleague Test", wa_number="+254700000031")
        mine = self.new_staff("Mine Test", wa_number="+254700000032", user_id=TENANT_ONE_STAFF_USER_ID)
        self.login(TENANT_ONE_STAFF_USER_ID)
        team = self.html(self.get("/team"))
        self.assertNotIn("+254700000031", team)
        self.assertIn("Hidden", team)
        self.assertIn("+254700000032", team)
        self.assertNotIn("+254700000031", self.html(self.get(f"/team/{other}")))
        self.assertIn("+254700000032", self.html(self.get(f"/team/{mine}")))
        self.login(TENANT_ONE_OWNER_USER_ID)
        self.assertIn("+254700000031", self.html(self.get("/team")))

    def test_staff_read_services_and_team_but_cannot_change_or_see_settings(self):
        self.login(TENANT_ONE_STAFF_USER_ID)
        for path in ("/services", "/team", f"/services/{self.sid}", f"/team/{self.s1}"):
            with self.subTest(path=path):
                page = self.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn(">Settings<", self.html(page).split('aria-label="Bookings"')[1][:600])
        self.assertNotIn("Save service", self.html(self.get(f"/services/{self.sid}")))
        self.assertNotIn("New service", self.html(self.get("/services")))
        self.assertNotIn("Save weekly hours", self.html(self.get(f"/team/{self.s1}")))
        self.assertEqual(self.get("/settings").status_code, 403)
        for path in ("/settings", "/services/new", f"/services/{self.sid}",
                     f"/services/{self.sid}/archive", f"/services/{self.sid}/staff", "/team/new",
                     f"/team/{self.s1}", f"/team/{self.s1}/deactivate", f"/team/{self.s1}/hours"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, name="x", display_name="x").status_code, 403)
        self.assertEqual(self.get("/services/new").status_code, 403)
        self.assertEqual(self.get("/team/new").status_code, 403)
        self.assertEqual(self.rows("select name from public.booking_services where tenant_id = %s", (T1,)),
                         [("Haircut",)])


class IsolationTests(DashboardCase):
    def setUp(self):
        super().setUp()
        self.set_config(tenant=T2, enabled=True)
        self.set_model("services", T2)
        with superuser() as cur:
            cur.execute("insert into public.booking_services (tenant_id, name, duration_minutes) "
                        "values (%s, 'Foreign Cut', 30) returning id", (T2,))
            self.foreign_service = str(cur.fetchone()[0])
            cur.execute("insert into public.booking_staff (tenant_id, display_name) values (%s, 'Foreign Sam') "
                        "returning id", (T2,))
            self.foreign_staff = str(cur.fetchone()[0])
            cur.execute("insert into public.booking_time_off (tenant_id, staff_id, start_at, end_at, kind) "
                        "values (%s, %s, '2027-06-01+00', '2027-06-02+00', 'leave') returning id",
                        (T2, self.foreign_staff))
            self.foreign_entry = str(cur.fetchone()[0])

    def test_ids_of_another_tenant_are_refused_everywhere(self):
        probes = (("get", f"/services/{self.foreign_service}", {}),
                  ("post", f"/services/{self.foreign_service}", {"name": "Taken", "duration_minutes": "30"}),
                  ("post", f"/services/{self.foreign_service}/archive", {}),
                  ("post", f"/services/{self.foreign_service}/staff", {"assign": self.s1}),
                  ("post", f"/services/{self.sid}/staff", {"assign": self.foreign_staff}),
                  ("get", f"/team/{self.foreign_staff}", {}),
                  ("post", f"/team/{self.foreign_staff}", {"display_name": "Taken"}),
                  ("post", f"/team/{self.foreign_staff}/deactivate", {}),
                  ("post", f"/team/{self.foreign_staff}/hours", {"start_1": ["09:00"], "end_1": ["10:00"]}),
                  ("post", f"/team/{self.foreign_staff}/time-off",
                   {"start_date": "2027-04-01", "end_date": "2027-04-01", "all_day": "1"}),
                  ("post", f"/services/{self.sid}/staff", {"listed": self.foreign_staff}),
                  ("get", f"/time-off/{self.foreign_entry}/remove", {}),
                  ("post", f"/time-off/{self.foreign_entry}/remove", {}),
                  ("get", f"/time-off/{self.foreign_entry}", {}),
                  ("post", f"/time-off/{self.foreign_entry}",
                   {"start_date": "2027-04-01", "end_date": "2027-04-01", "all_day": "1"}))
        for method, path, form in probes:
            with self.subTest(method=method, path=path):
                response = self.get(path) if method == "get" else self.post(path, **form)
                self.assertEqual(response.status_code, 404)
        self.assertEqual(self.rows("select name, is_active from public.booking_services where id = %s",
                                   (self.foreign_service,)), [("Foreign Cut", True)])
        self.assertEqual(self.rows("select display_name, is_active from public.booking_staff where id = %s",
                                   (self.foreign_staff,)), [("Foreign Sam", True)])
        self.assertEqual(self.rows("select count(*) from public.booking_working_hours where staff_id = %s",
                                   (self.foreign_staff,)), [(0,)])
        self.assertEqual(self.rows("select start_at::date from public.booking_time_off where id = %s",
                                   (self.foreign_entry,)), [(datetime(2027, 6, 1).date(),)])

    def test_the_tenant_comes_from_the_session_not_the_form(self):
        response = self.post("/services/new", name="Sneaky", duration_minutes="30",
                             tenant_id=T2)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("select tenant_id::text from public.booking_services where name = 'Sneaky'"),
                         [(T1,)])
        # the owner of tenant one has no access to tenant two's screens at all
        self.assertEqual(self.get("/services", tenant=T2).status_code, 403)
        self.assertEqual(self.post("/services/new", tenant=T2, name="Nope",
                                   duration_minutes="30").status_code, 403)

    def test_the_lists_show_only_this_tenants_rows(self):
        page = self.html(self.get("/services")) + self.html(self.get("/team"))
        self.assertNotIn("Foreign", page)


# ===========================================================================================
class EnableSwitchTests(DashboardCase):
    """Platform admin: business model + bookings.enabled, merged into the configuration."""

    def setUp(self):
        super().setUp()
        self.audit = patch.object(admin_bookings.audit, "record")
        self.record = self.audit.start()
        self.addCleanup(self.audit.stop)
        self.admin = str(uuid.uuid4())

    def switch(self, **form):
        return admin_bookings.save_switch(self.settings, self.admin, T1, form)

    def test_enable_and_disable_without_touching_data_or_other_settings(self):
        # Phase 4b-3: turning bookings ON goes through Bot Studio (see test_booking_enable_gate); the
        # live save refuses it, so the tenant is switched on directly here. Off is always allowed.
        self.set_config(enabled=True, auto_confirm=False)
        config = self.config()
        self.assertEqual(config["bookings"]["enabled"], True)
        self.assertEqual(config["bookings"]["auto_confirm"], False)          # other rules survive
        self.assertIn("message_retention_days", config)                      # unrelated config survives
        self.assertTrue(self.switch(business_model="hybrid", bookings_enabled="0"))
        config = self.config()
        self.assertEqual((config["business_model"], config["bookings"]["enabled"]), ("hybrid", False))
        self.assertEqual(config["bookings"]["auto_confirm"], False)          # other rules survive
        self.assertEqual(self.rows("select count(*) from public.booking_services where tenant_id = %s",
                                   (T1,)), [(1,)])
        self.assertEqual(self.rows("select count(*) from public.booking_staff where tenant_id = %s",
                                   (T1,)), [(2,)])
        actions = [call.args[3] for call in self.record.call_args_list]
        self.assertIn("bookings.switch_changed", actions)
        self.assertIn("tenant.config_updated", actions)            # the same audit as other config edits
        last = self.record.call_args_list[-1].args
        self.assertEqual(last[5], T1)
        self.assertEqual(last[6]["enabled"], False)

    def test_unknown_models_are_refused_and_nothing_changes(self):
        before = self.config()
        for model in ("clinic", "", None):
            with self.subTest(model=model), self.assertRaises(ServiceError):
                self.switch(business_model=model, bookings_enabled="1")
        self.assertEqual(self.config(), before)

    def test_turning_it_off_makes_the_dashboard_404_again(self):
        self.assertEqual(self.get("/services").status_code, 200)
        self.switch(business_model="services", bookings_enabled="0")
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()
        # T1033: off no longer hides setup for a services business (it shows the "off" banner) ...
        self.assertEqual(self.get("/services").status_code, 200)
        self.assertEqual(self.get("").status_code, 200)
        self.assertIn("Bookings are off", self.html(self.get("/services")))
        self.assertEqual(self.post("/new", name="x").status_code, 404)
        # ... but a products business is still a 404
        self.set_model("products")
        self.assertEqual(self.get("/services").status_code, 404)
        self.set_model("services")
        self.set_config(enabled=True)
        self.set_model("products")
        self.assertEqual(self.get("/services").status_code, 404)
        self.set_model("services")
        self.assertEqual(self.get("/services").status_code, 200)
        self.assertEqual(self.rows("select name from public.booking_services where tenant_id = %s", (T1,)),
                         [("Haircut",)])

    def test_the_admin_page_renders_and_saves(self):
        admin_app = self.app.test_client()
        with admin_app.session_transaction() as session:
            session.update(user_id=self.admin, exp=time_module.time() + 600, csrf_token=CSRF)
        tenant = {"id": T1, "name": "Cindy Bakes", "slug": "cindy-bakes", "status": "active"}
        with patch("platform_admin.authz.platform_db.is_platform_admin", return_value=True), \
                patch("platform_admin.routes._tenant", return_value=tenant):
            page = admin_app.get(f"/tenants/{T1}/bookings")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Business model", page.get_data(as_text=True))
            response = admin_app.post(f"/tenants/{T1}/bookings", data={
                "csrf_token": CSRF, "business_model": "services", "bookings_enabled": "1"})
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.config()["business_model"], "services")

    def test_bookings_section_is_registered_in_the_configuration_editor(self):
        from platform_admin.services import bot_config
        self.assertIn("bookings", bot_config.SECTION_BY_NAME)


class PageShellTests(DashboardCase):
    """Every new page renders for the owner, with the sub-navigation and no inline JS/CSS."""

    def test_pages_render_without_inline_scripts_or_styles(self):
        entry = self.call(b.add_time_off, staff_id=self.s1, start_at=datetime(2027, 5, 1, tzinfo=timezone.utc),
                          end_at=datetime(2027, 5, 2, tzinfo=timezone.utc), kind="leave")
        for path in ("/services", "/services/new", f"/services/{self.sid}", "/team", "/team/new",
                     f"/team/{self.s1}", f"/time-off/{entry['id']}", "/settings"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                page = self.html(response)
                self.assertIn('class="subnav"', page)
                self.assertIn(">Services<", page)
                self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", page))
                self.assertIsNone(re.search(r"\sstyle=|\sonclick=|\sonchange=", page))
        self.assertEqual(self.get("").status_code, 200)               # /bookings is the calendar (2b)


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
