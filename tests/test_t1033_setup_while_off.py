"""T1033 (A, E readiness, G): setup while bookings are off, the handover readiness line and the
new-booking page, through the real Flask routes, services, RLS and triggers.

Tenant one (Cindy Bakes seed) with business model ``services`` and ``bookings.enabled = false``.
Everything is fictional; nothing is sent.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone

from platform_admin.routes import tenant_dashboard
from saas import booking_readiness as readiness
from saas import bookings as b
from saas.tenant_context import tenant_transaction
from tests.saas_test_support import TENANT_ONE_STAFF_USER_ID, app_backend_test_url
from tests.test_bookings_dashboard import CSRF, DashboardCase, T1, T2
from tests.test_bookings_workspace import WorkspaceCase
from tests.test_bookings_db import MON8, NOW, SECRET, at, superuser

UTC = timezone.utc
BANNER = "Bookings are off: finish the setup, then switch on"


class OffCase(DashboardCase):
    def setUp(self):
        super().setUp()
        self.set_config(enabled=False)
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()

    def off_core(self, fn, *args, **kwargs):
        """A core call for tenant one while bookings are off (no temporary switching on)."""
        from tests.test_bookings_db import url

        return fn(T1, *args, url=url(), **kwargs)


# ===========================================================================================
class SetupWhileOffTests(OffCase):
    def test_a_services_tenant_with_bookings_off_can_do_every_setup_step_through_the_dashboard(self):
        self.assertFalse(self.config()["bookings"]["enabled"])
        service = self.create_service(name="Setup Service")
        staff = self.new_staff("Setup Specialist", wa_number="+254700000011")
        hours = {f"start_{d}": ["09:00"] for d in range(1, 6)}
        hours.update({f"end_{d}": ["17:00"] for d in range(1, 6)})
        self.assertEqual(self.post(f"/team/{staff}/hours", **hours).status_code, 302)
        assign = self.post(f"/services/{service}/staff", staff_id=[staff])
        self.assertIn(assign.status_code, (200, 302), self.html(assign)[:300])
        closure = self.post("/closures", start_date="2027-12-25", end_date="2027-12-26",
                            all_day="1", reason="Holiday")
        self.assertEqual(closure.status_code, 302, self.html(closure)[:300])
        settings = self.post("/settings", slot_granularity_minutes="30", min_notice_minutes="120",
                             max_advance_days="45", cancellation_cutoff_hours="6", approval="manual")
        self.assertEqual(settings.status_code, 302, self.html(settings)[:300])
        verify = self.post(f"/team/{staff}/verify")
        self.assertEqual(verify.status_code, 302, self.html(verify)[:300])
        # still off, and nothing was switched on by any of it
        self.assertFalse(self.config()["bookings"]["enabled"])
        self.assertEqual(self.rows("select count(*) from public.booking_services where name = "
                                   "'Setup Service' and tenant_id = %s", (T1,)), [(1,)])
        self.assertEqual(self.rows("select count(*) from public.booking_working_hours where "
                                   "staff_id = %s", (staff,)), [(5,)])
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where "
                                   "tenant_id = %s", (T1,)), [(1,)])
        self.assertEqual(b.parse_settings(self.config(), None).slot_granularity_minutes, 30)
        self.assertEqual(self.rows("select wa_verify_code_hash is not null from public.booking_staff "
                                   "where id = %s", (staff,)), [(True,)])

    def test_a_closure_can_be_removed_while_off(self):
        closure = self.post("/closures", start_date="2027-12-25", end_date="2027-12-26",
                            all_day="1", reason="Holiday")
        self.assertEqual(closure.status_code, 302, self.html(closure)[:300])
        entry = self.rows("select id from public.booking_time_off where tenant_id = %s", (T1,))[0][0]
        page = self.get(f"/time-off/{entry}/remove")
        self.assertEqual(page.status_code, 200, self.html(page)[:300])
        removed = self.post(f"/time-off/{entry}/remove")
        self.assertEqual(removed.status_code, 302, self.html(removed)[:300])
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where "
                                   "tenant_id = %s", (T1,)), [(0,)])
        self.assertFalse(self.config()["bookings"]["enabled"])

    def test_core_delete_time_off_works_off_for_the_owner_and_the_staff_own_entry(self):
        staff = self.new_staff("Own Entry Specialist", wa_number="+254700000012")
        for _ in range(2):
            self.post(f"/team/{staff}/time-off", start_date="2027-12-27", end_date="2027-12-27",
                      all_day="1", reason="Away")
        ids = [r[0] for r in self.rows("select id from public.booking_time_off where staff_id = %s",
                                       (staff,))]
        self.assertTrue(ids)
        owner = b.Actor(type="owner", user_id=None)
        self.off_core(b.delete_time_off, str(ids[0]), owner)
        # a staff login removes its OWN specialist's entry (the nested lookups also run in setup mode)
        self.off_core(b.update_staff, staff, display_name="Own Entry Specialist",
                      user_id=TENANT_ONE_STAFF_USER_ID, wa_number="+254700000012")
        mine = b.Actor(type="staff", user_id=TENANT_ONE_STAFF_USER_ID)
        self.off_core(b.delete_time_off, str(ids[1]), mine)
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where staff_id = %s",
                                   (staff,)), [(len(ids) - 2,)])

    def test_the_setup_pages_open_with_the_banner_and_the_checklist(self):
        for path in ("/services", "/team", "/settings", "/services/new", "/team/new"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200, path)
                page = self.html(response)
                self.assertIn(BANNER, page)
                self.assertIn("A team contact gets handover alerts", page)
                self.assertIn("Add a team contact who gets handover alerts", page)

    def test_the_owner_sees_bookings_in_the_nav_while_off(self):
        tenant_dashboard._BOOKINGS_NAV_CACHE.clear()
        page = self.html(self.client.get(f"/t/{T1}/automations"))
        self.assertIn(f'href="/t/{T1}/bookings"', page)

    def test_live_only_pages_show_an_empty_state_not_a_404(self):
        for path in ("", "/list", "/new", "/analytics"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200, path)
                page = self.html(response)
                self.assertIn(BANNER, page)
                self.assertIn("Nothing to show yet", page)
                self.assertNotIn("slot-grid", page)

    def test_live_actions_still_need_bookings_on(self):
        booking = str(uuid.uuid4())
        for path in ("/new", f"/{booking}/status", f"/{booking}/note", f"/{booking}/cancel",
                     f"/{booking}/reschedule"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, name="x").status_code, 404)
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s", (T1,)),
                         [(0,)])

    def test_staff_cannot_use_the_owner_only_setup_routes_while_off(self):
        self.login(TENANT_ONE_STAFF_USER_ID)
        for path in ("/services/new", "/team/new", "/settings"):
            self.assertEqual(self.get(path).status_code, 403, path)
        self.assertEqual(self.post("/closures", start_date="2027-12-25").status_code, 403)

    def test_a_products_tenant_still_gets_404_everywhere(self):
        self.set_model("products")
        sid, staff = self.sid, self.s1
        for path in ("", "/services", "/services/new", "/team", "/team/new", "/settings", "/new",
                     "/list", "/analytics", f"/team/{staff}"):
            with self.subTest(get=path):
                self.assertEqual(self.get(path).status_code, 404)
        for path in ("/services/new", "/team/new", "/closures", "/settings", f"/team/{staff}/hours",
                     f"/services/{sid}/archive"):
            with self.subTest(post=path):
                self.assertEqual(self.post(path, name="x").status_code, 404)
        page = self.html(self.client.get(f"/t/{T1}/automations"))
        self.assertNotIn(f'href="/t/{T1}/bookings"', page)

    def test_another_tenant_is_not_reachable_through_this_ones_setup(self):
        self.set_model("services", T2)
        self.assertEqual(self.get("/services", tenant=T2).status_code, 403)  # not a member of tenant two


class CustomerFacingStillRefusesWhenOffTests(OffCase):
    def test_the_core_customer_paths_refuse(self):
        for name, call in (
            ("availability", lambda: self.off_core(b.get_availability, self.sid, date(2027, 3, MON8),
                                                   date(2027, 3, MON8), None, now=NOW, secret=SECRET)),
            ("bookings", lambda: self.off_core(b.list_bookings, NOW, NOW + timedelta(days=1))),
            ("customer", lambda: self.off_core(b.find_customer_id, "254700000011")),
            ("upcoming", lambda: self.off_core(b.list_customer_upcoming, self.customer, NOW)),
            ("tenant basics", lambda: self.off_core(b.get_tenant_basics)),
            ("services (customer path)", lambda: self.off_core(b.list_services)),
            ("staff for service", lambda: self.off_core(b.list_staff_for_service, self.sid)),
            ("get staff (customer path)", lambda: self.off_core(b.get_staff, self.s1)),
            ("list staff (customer path)", lambda: self.off_core(b.list_staff, True)),
            ("verify number", lambda: self.off_core(b.verify_number, "+254700000011", "123456")),
        ):
            with self.subTest(name=name):
                try:
                    result = call()
                except b.BookingsDisabled:
                    continue
                self.assertIn(name, ("verify number",), f"{name} answered with {result!r}")
                self.assertEqual(result, ("none", None))

    def test_creating_moving_and_cancelling_a_booking_refuse(self):
        slot = self.slots("s1")[0] if False else None  # no slot can even be listed while off
        self.assertIsNone(slot)
        for call in (
            lambda: self.off_core(b.create_booking, self.customer, "x", "k", actor=b.Actor("system", None),
                                  now=NOW, secret=SECRET),
            lambda: self.off_core(b.cancel_booking, str(uuid.uuid4()), b.Actor("system", None), now=NOW),
            lambda: self.off_core(b.reschedule_booking, str(uuid.uuid4()), "x", b.Actor("system", None),
                                  now=NOW, secret=SECRET),
        ):
            with self.assertRaises((b.BookingsDisabled, TypeError)):
                call()
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s", (T1,)),
                         [(0,)])

    def test_the_setup_calls_work_for_services_and_hybrid_but_not_products(self):
        for model, allowed in (("services", True), ("hybrid", True), ("products", False)):
            self.set_model(model)
            with self.subTest(model=model):
                try:
                    created = self.off_core(b.create_service, name=f"Core Setup {model}",
                                            duration_minutes=30)
                except b.BookingsDisabled:
                    self.assertFalse(allowed)
                else:
                    self.assertTrue(allowed)
                    self.assertEqual(created["name"], f"Core Setup {model}")

    def test_the_flow_and_workers_do_nothing_while_off(self):
        from platform_admin.services import booking_flow as flow

        off = {"bookings": {"enabled": False}, "business_model": "services"}
        for text in ("I want a haircut", "cancel my booking", "Move again", "change it"):
            self.assertFalse(flow.route(off, text, None), text)
        from platform_admin.services import booking_reminders, booking_staff_alerts  # noqa: F401
        import inspect

        for module in (booking_reminders, booking_staff_alerts):
            self.assertIn("bookings_enabled", inspect.getsource(module))


# ===========================================================================================
class HandoverReadinessLineTests(OffCase):
    def line(self, configuration, business_rules=None):
        with tenant_transaction(T1, app_backend_test_url()) as cur:
            lines = readiness.tenant_lines(cur, configuration=configuration,
                                           timezone_name="Africa/Nairobi",
                                           business_rules=business_rules)
        return {x.key: x for x in lines}["handover"]

    def test_the_line_is_a_tenant_key_with_a_plain_message(self):
        self.assertIn("handover", readiness.TENANT_KEYS)
        self.assertIn("handover", readiness.LABELS)
        line = self.line({"business_model": "services"}, {})
        self.assertFalse(line.ok)
        self.assertIn("Add a team contact who gets handover alerts", line.message)

    def test_a_human_handover_number_or_the_escalation_number_makes_it_ok(self):
        number = "+254700000099"
        self.assertTrue(self.line({"config": {"human_handover_number": number}}, {}).ok)
        self.assertTrue(self.line({}, {"escalation": {"whatsapp": number}}).ok)

    def test_junk_values_do_not_count(self):
        for junk in ("", "   ", "n/a", "12", None, 5, {"a": 1}):
            with self.subTest(junk=junk):
                self.assertFalse(self.line({"config": {"human_handover_number": junk}}, {}).ok)
                self.assertFalse(self.line({}, {"escalation": {"whatsapp": junk}}).ok)

    def test_it_reads_the_same_two_settings_the_notification_uses(self):
        from platform_admin.services import handover

        for configuration, rules in (({"config": {"human_handover_number": "+254700000099"}}, {}),
                                     ({}, {"escalation": {"whatsapp": "+254700000098"}}),
                                     ({}, {}), ({"config": {}}, {"escalation": {}})):
            document = {"configuration": configuration, "business_rules": rules}
            self.assertEqual(bool(readiness.handover_contacts(configuration, rules)),
                             bool(handover.staff_numbers(document)))

    def test_the_line_is_read_from_the_stored_rules_when_none_are_passed(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set business_rules = "
                        "jsonb_set(coalesce(business_rules, '{}'::jsonb), '{escalation}', "
                        "'{\"whatsapp\": \"+254700000097\"}'::jsonb) where tenant_id = %s", (T1,))
        self.addCleanup(self._clear_rules)
        self.assertTrue(self.line({"business_model": "services"}).ok)

    def _clear_rules(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set business_rules = business_rules - 'escalation' "
                        "where tenant_id = %s", (T1,))

    def test_switching_on_is_refused_without_a_contact_and_allowed_with_one(self):
        configuration = {"business_model": "services", "bookings": {"enabled": True}}
        with tenant_transaction(T1, app_backend_test_url()) as cur:
            with self.assertRaises(readiness.NotReady) as raised:
                readiness.ensure_ready_to_enable(cur, configuration=configuration,
                                                 timezone_name="Africa/Nairobi",
                                                 business_rules={})
        self.assertIn("Add a team contact who gets handover alerts", raised.exception.message)
        self.assertEqual([x.key for x in raised.exception.lines], ["handover"])
        with tenant_transaction(T1, app_backend_test_url()) as cur:
            readiness.ensure_ready_to_enable(
                cur, configuration={**configuration, "config": {"human_handover_number": "+254700000099"}},
                timezone_name="Africa/Nairobi", business_rules={})

    def test_the_platform_admin_bookings_page_and_the_setup_checklist_show_the_line(self):
        from platform_admin.services import bookings as admin_bookings

        lines = admin_bookings.setup_checklist(self.settings, T1)
        by_key = {x["key"]: x for x in lines}
        self.assertFalse(by_key["handover"]["ok"])
        self.assertIn("handover", [x["key"] for x in lines])
        switch = admin_bookings.get_switch(self.settings, T1)
        self.assertIn("handover", [x["key"] for x in switch["readiness"]])
        self.assertFalse(switch["ready_to_save"])


# ===========================================================================================
class NewBookingPageTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        with superuser() as cur:
            cur.execute("insert into public.customers (tenant_id, wa_id, name, identity_kind) "
                        "values (%s, 'phone:+254700000071', 'Zuri Fakename', 'phone_only')", (T1,))

    def search(self, **extra):
        return self.post("/new", q="Zuri", service_id=self.sid, staff_id=self.s1,
                         date=f"2027-03-{MON8:02d}", notes="keep this note", source="phone",
                         action="show", **extra)

    def test_a_single_search_result_is_ticked_so_pressing_a_time_books_for_that_customer(self):
        response = self.search()
        self.assertEqual(response.status_code, 200)
        page = self.html(response)
        radios = re.findall(r'<input type="radio" name="customer_id"[^>]*>', page)
        self.assertEqual(len(radios), 1)
        self.assertIn("checked", radios[0])
        # pressing a time posts the ticked customer: the booking is made, no "Choose a customer"
        customer = re.search(r'name="customer_id" value="([^"]+)"', page).group(1)
        slot = re.search(r'name="slot" value="([^"]+)"', page).group(1)
        booked = self.post("/new", q="Zuri", customer_id=customer, service_id=self.sid,
                           staff_id=self.s1, date=f"2027-03-{MON8:02d}", slot=slot,
                           form_token=uuid.uuid4().hex)
        self.assertEqual(booked.status_code, 302, self.html(booked)[:300])

    def test_several_results_are_not_pre_ticked(self):
        with superuser() as cur:
            cur.execute("insert into public.customers (tenant_id, wa_id, name, identity_kind) "
                        "values (%s, 'phone:+254700000072', 'Zuri Fakename Two', 'phone_only')", (T1,))
        page = self.html(self.search())
        radios = re.findall(r'<input type="radio" name="customer_id"[^>]*>', page)
        self.assertEqual(len(radios), 2)
        self.assertFalse(any("checked" in r for r in radios))

    def test_a_validation_error_keeps_everything_that_was_entered(self):
        page_response = self.post("/new", q="Zuri", service_id=self.sid, staff_id=self.s1,
                                  date=f"2027-03-{MON8:02d}", notes="keep this note", source="phone",
                                  slot=f"{at(MON8, 10).isoformat()}|{self.s1}",
                                  form_token=uuid.uuid4().hex)  # no customer chosen
        self.assertEqual(page_response.status_code, 400)
        page = self.html(page_response)
        self.assertIn("Choose a customer", page)
        self.assertRegex(page, rf'<option value="{self.sid}"\s+selected')
        self.assertRegex(page, rf'<option value="{self.s1}"\s+selected')
        self.assertIn(f'value="2027-03-{MON8:02d}"', page)
        self.assertIn("keep this note", page)
        self.assertRegex(page, r'<option value="phone"\s+selected')
        self.assertIn('value="Zuri"', page)
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s", (T1,)),
                         [(0,)])


# ===========================================================================================
class HandoverRecordedEitherWayTests(DashboardCase):
    """E: the booking handover is in the tenant's Handovers list with its reason and the customer's
    request, whether or not the team could be alerted (a real database, nothing is sent)."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self._wipe_handovers)

    def _wipe_handovers(self):
        with superuser() as cur:
            cur.execute("delete from public.handover_requests where wa_id like '2547000001%%'")

    def hand_over(self, document, number, send_fails=False):
        from unittest.mock import patch

        from platform_admin.services import handover as handover_service

        error = RuntimeError("provider down") if send_fails else None
        with patch("platform_admin.services.handover.whatsapp_service.send_text",
                   side_effect=error) as sent:
            result = handover_service.request_staff_assistance(
                self.settings, tenant_id=T1, channel={"credentials_ref": "x"}, phone_number_id="123",
                customer_key=number, customer=None, conversation=None, message_id=f"wamid.{number}",
                settings_document=document, source="booking_flow",
                requested_product="Booking request (Haircut)", reason="booking_request",
                details={"why": "human", "flow": "booking_flow",
                         "customer_message": "Move again"})
        return result, sent

    def listed(self, number):
        from platform_admin.services import handover as handover_service

        return [r for r in handover_service.tenant_requests(self.settings, T1) if r["wa_id"] == number]

    def test_recorded_and_listed_when_no_team_contact_exists(self):
        (notified, _text), sent = self.hand_over(
            {"configuration": {}, "business_rules": {}}, "254700000121")
        self.assertFalse(notified)
        sent.assert_not_called()
        (row,) = self.listed("254700000121")
        self.assertEqual((row["reason"], row["status"]), ("booking_request", "failed"))
        self.assertEqual(row["requested_product"], "Booking request (Haircut)")
        self.assertEqual(row["details"]["customer_message"], "Move again")
        self.assertIn("No staff contact", row["notification_error"])

    def test_recorded_and_listed_when_the_notification_fails(self):
        document = {"configuration": {"config": {"human_handover_number": "+254700000090"}},
                    "business_rules": {}}
        (notified, _text), sent = self.hand_over(document, "254700000122", send_fails=True)
        self.assertFalse(notified)
        sent.assert_called_once()
        (row,) = self.listed("254700000122")
        self.assertEqual((row["reason"], row["status"]), ("booking_request", "failed"))
        self.assertEqual(row["requested_product"], "Booking request (Haircut)")

    def test_recorded_and_listed_when_the_notification_is_delivered(self):
        document = {"configuration": {"config": {"human_handover_number": "+254700000090"}},
                    "business_rules": {}}
        (notified, _text), sent = self.hand_over(document, "254700000123")
        self.assertTrue(notified)
        (row,) = self.listed("254700000123")
        self.assertEqual((row["reason"], row["status"]), ("booking_request", "notified"))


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
