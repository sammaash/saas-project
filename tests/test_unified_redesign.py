"""Unified redesign (2026-12): one shell for every role, PWA, security headers and the
minor audit fixes F-005..F-013.

No database is touched: membership checks and services are patched, as in test_tenant_auth.
"""

from __future__ import annotations

import json
import re
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from platform_admin.routes import audit_action_label, audit_actor_label
from platform_admin.routes import tenant_dashboard as tenant_dashboard_module
from platform_admin.services import customers as customers_service
from platform_admin.services import handover as handover_service
from test_tenant_auth import TENANT_A, _TenantAppTestCase

PROFILE = {
    "tenant": {"id": TENANT_A, "name": "Parts Co", "slug": "parts-co", "status": "active"},
    "settings": {"timezone": "Africa/Nairobi", "currency": "KES"},
}
OWNER_ONLY_LINKS = ("/broadcasts", "/bot-quality", "/whatsapp", "/settings")


class _Portal(_TenantAppTestCase):
    def setUp(self):
        super().setUp()
        tenant_dashboard_module._NAME_CACHE.clear()
        self._seed_tenant_session()

    def _get(self, path, role="owner", **patches):
        with patch("saas.tenant_membership.membership_for", return_value={"role": role}), patch(
            "platform_admin.routes.tenant_dashboard.tenants_service.get_profile", return_value=PROFILE
        ), patch(
            "platform_admin.routes.tenant_dashboard.catalogue_service.list_catalogue", return_value=[]
        ):
            return self.client.get(path)


class ShellTests(_Portal):
    def test_business_shell_has_accessible_navigation_and_pwa_hooks(self):
        page = self._get(f"/t/{TENANT_A}/catalogue").get_data(as_text=True)
        for marker in ('class="skip-link" href="#main"', 'id="sidebar"', 'aria-controls="sidebar"',
                       'aria-expanded="false"', 'class="tabbar"', 'rel="manifest"',
                       'name="theme-color"', "shell.js", 'aria-current="page"', 'id="update-banner"'):
            self.assertIn(marker, page)
        # the business name, not "tenant", heads the shell
        self.assertIn("Parts Co", page)
        self.assertNotRegex(page, r"(?i)tenant (portal|sign in)")

    def test_business_navigation_order_puts_everyday_work_first(self):
        page = self._get(f"/t/{TENANT_A}/catalogue").get_data(as_text=True)
        nav = page[page.index('<nav class="nav"'):page.index("</nav>", page.index('<nav class="nav"'))]
        labels = re.findall(r"<span>([^<]+)</span></a>", nav)
        self.assertEqual(labels[:2], ["Catalogue", "Quotations"])
        self.assertNotIn("Chats", labels)  # Chats is on the rail and tab bar, not in More
        self.assertIn("Customers", labels)
        self.assertNotIn("Enquiries", labels)

    def test_staff_do_not_see_owner_only_items(self):
        page = self._get(f"/t/{TENANT_A}/catalogue", role="staff").get_data(as_text=True)
        nav = page[page.index('<nav class="nav"'):page.index("</nav>", page.index('<nav class="nav"'))]
        for suffix in OWNER_ONLY_LINKS:
            self.assertNotIn(f'/t/{TENANT_A}{suffix}"', nav, suffix)
        self.assertIn(f'/t/{TENANT_A}/inbox"', page)  # Chats: rail and tab bar (not repeated in More)

    def test_owner_only_pages_still_refuse_staff_on_the_server(self):
        for suffix in OWNER_ONLY_LINKS:
            response = self._get(f"/t/{TENANT_A}{suffix}", role="staff")
            self.assertEqual(response.status_code, 403, suffix)
            self.assertIn("You don&#39;t have access", response.get_data(as_text=True))

    def test_owner_sees_owner_items(self):
        page = self._get(f"/t/{TENANT_A}/catalogue").get_data(as_text=True)
        for suffix in OWNER_ONLY_LINKS:
            self.assertIn(f'/t/{TENANT_A}{suffix}"', page, suffix)

    def test_admin_shell_has_no_onboard_nav_item(self):
        self._seed_admin_session()
        with patch("platform_admin.authz.platform_db.is_platform_admin", return_value=True), patch(
            "platform_admin.routes.tenant_service.list_tenants", return_value=[]
        ):
            response = self.client.get("/tenants")
        page = response.get_data(as_text=True)
        nav = page[page.index('<nav class="nav"'):page.index("</nav>", page.index('<nav class="nav"'))]
        self.assertNotIn("/tenants/onboard", nav)
        self.assertIn("Businesses", nav)


class ErrorPageTests(_Portal):
    def test_business_404_is_friendly_and_stays_in_the_business_workspace(self):
        response = self._get(f"/t/{TENANT_A}/no-such-page")
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 404)
        self.assertIn("Page not found", page)
        self.assertIn("We couldn&#39;t find that page.", page)
        self.assertNotIn("The requested URL was not found", page)
        self.assertNotIn("Platform admin", page)
        self.assertIn('href="/t/"', page)

    def test_signed_out_404_offers_sign_in(self):
        self.client.delete_cookie("session")
        with self.client.session_transaction() as session:
            session.clear()
        page = self.client.get("/t/no-such-page").get_data(as_text=True)
        self.assertIn("Sign in", page)


class PwaAndHeaderTests(_Portal):
    def test_manifest(self):
        response = self.client.get("/manifest.webmanifest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/manifest+json")
        doc = json.loads(response.get_data(as_text=True))
        self.assertEqual(doc["display"], "standalone")
        self.assertEqual(doc["start_url"], "/start")
        sizes = {(i["sizes"], i["purpose"]) for i in doc["icons"]}
        self.assertTrue({("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= sizes)
        for icon in doc["icons"]:
            self.assertEqual(self.client.get(icon["src"]).status_code, 200)

    def test_service_worker_never_caches_pages_or_posts(self):
        response = self.client.get("/sw.js")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertEqual(response.headers["Service-Worker-Allowed"], "/")
        source = response.get_data(as_text=True)
        self.assertNotIn("__BUILD_ID__", source)
        self.assertIn('request.method !== "GET"', source)
        self.assertIn('request.mode === "navigate"', source)
        self.assertIn("/offline", source)
        # only /static/ is ever put in the cache
        self.assertIn('url.pathname.startsWith("/static/")', source)
        self.assertEqual(source.count("cache.put("), 1)

    def test_offline_page_is_generic(self):
        page = self.client.get("/offline").get_data(as_text=True)
        self.assertIn("You're offline", page)
        self.assertNotIn("member@example.test", page)

    def test_start_routes_to_the_signed_in_workspace(self):
        self.assertTrue(self.client.get("/start").headers["Location"].endswith("/t/"))

    def test_csp_allows_manifest_and_worker_only_from_self(self):
        csp = self.client.get("/offline").headers["Content-Security-Policy"]
        self.assertIn("manifest-src 'self'", csp)
        self.assertIn("worker-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)

    def test_hsts_only_when_cookies_are_secure(self):
        self.assertNotIn("Strict-Transport-Security", self.client.get("/offline").headers)
        from platform_admin.app import create_app
        from platform_admin.config import Settings
        from test_tenant_auth import _AcceptAll
        secure = create_app(Settings(secret_key="s" * 40, cookie_secure=True),
                            authenticator=_AcceptAll()).test_client()
        self.assertEqual(secure.get("/offline").headers["Strict-Transport-Security"],
                         "max-age=31536000; includeSubDomains")

    def test_pages_are_never_stored_but_fingerprinted_assets_are_immutable(self):
        page = self._get(f"/t/{TENANT_A}/catalogue")
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        href = re.search(r'href="(/static/app\.css\?v=[0-9a-f]{12})"', page.get_data(as_text=True)).group(1)
        asset = self.client.get(href)
        self.assertEqual(asset.status_code, 200)
        self.assertIn("immutable", asset.headers["Cache-Control"])
        stale = self.client.get("/static/app.css?v=000000000000")
        self.assertEqual(stale.headers["Cache-Control"], "no-cache")


class MinorFindingTests(_Portal):
    def test_f006_template_status_wording(self):
        from platform_admin.services import message_templates
        self.assertEqual(message_templates.STATUS_LABELS["owner_approved"], "Ready to submit to Meta")

    def test_f007_settings_explains_who_changes_what_and_hides_the_slug(self):
        page = self._get(f"/t/{TENANT_A}/settings").get_data(as_text=True)
        self.assertIn("Need to change something?", page)
        self.assertNotIn("parts-co", page)
        self.assertNotIn("Slug", page)

    def test_f011_audit_labels(self):
        self.assertEqual(audit_action_label("bot.version_activated"), "Bot: version activated")
        self.assertEqual(audit_action_label("tenant_settings.updated"), "Tenant settings: updated")
        self.assertEqual(audit_action_label(""), "Activity")
        people = {"u1": "owner@example.test (owner)"}
        self.assertEqual(audit_actor_label({"actor_user_id": "u1", "actor_type": "tenant"}, people),
                         "owner@example.test (owner)")
        self.assertEqual(audit_actor_label({"actor_type": "system"}, {}), "Samma (automatic)")
        self.assertTrue(audit_actor_label({"actor_user_id": "abcdef0123", "actor_type": "platform"},
                                          {}).startswith("Platform admin (abcdef01"))

    def test_f008_simulator_filter_sql_has_no_percent_sign(self):
        clause = customers_service.SIMULATOR_CUSTOMER_FILTER.format(alias="cu.")
        self.assertEqual(clause, " and not starts_with(cu.wa_id, 'simulator-')")
        self.assertNotIn("%", clause)
        self.assertIn("q.customer_wa_id = cu.wa_id", customers_service.display_name_sql("cu."))

    def test_f008_business_handover_list_hides_the_simulator(self):
        rows = [{"wa_id": "simulator-123", "status": "pending"}, {"wa_id": "254700000000", "status": "pending"}]
        with patch("platform_admin.services.handover.handover_store.list_requests", return_value=rows):
            visible = handover_service.tenant_requests(_settings_stub(), TENANT_A, hide_simulator=True)
            everything = handover_service.tenant_requests(_settings_stub(), TENANT_A)
            summary = handover_service.status_summary(_settings_stub(), TENANT_A, hide_simulator=True)
        self.assertEqual([r["wa_id"] for r in visible], ["254700000000"])
        self.assertEqual(len(everything), 2)
        self.assertEqual(summary["pending"], 1)

    def test_f008_business_routes_ask_for_the_simulator_to_be_hidden(self):
        with patch("platform_admin.routes.tenant_dashboard.customers_service.list_customers",
                   return_value=([], 0)) as listing:
            self._get(f"/t/{TENANT_A}/enquiries")
        self.assertTrue(listing.call_args.kwargs.get("hide_simulator"))
        with patch("platform_admin.routes.tenant_dashboard.handover_service.tenant_requests",
                   return_value=[]) as requests_, patch(
                "platform_admin.routes.tenant_dashboard.handover_service.status_summary",
                return_value={}) as summary:
            self._get(f"/t/{TENANT_A}/handovers")
        self.assertTrue(requests_.call_args.kwargs.get("hide_simulator"))
        self.assertTrue(summary.call_args.kwargs.get("hide_simulator"))

    def test_customers_page_is_called_customers(self):
        with patch("platform_admin.routes.tenant_dashboard.customers_service.list_customers",
                   return_value=([], 0)):
            page = self._get(f"/t/{TENANT_A}/enquiries").get_data(as_text=True)
        self.assertIn("<h1>Customers</h1>", page)


class AssistantSummaryTests(_Portal):
    STORED = {
        "configuration": {"knowledge_base": {"faqs": [{"q": "a", "a": "b"}], "documents": ["menu.pdf"],
                                             "website_link": "https://example.test"},
                          "config": {"human_handover_number": "+254700000000"}},
        "business_rules": {"payment_methods": ["M-Pesa"], "escalation": {"after_tries": 2}},
        "bot_persona": {"bot_name": "Ava", "tone": "Warm"},
        "business_hours": {"greeting": "Hello!"},
    }

    def test_summary_counts_and_never_returns_contact_numbers(self):
        from platform_admin.services import assistant_summary
        products = [{"is_active": True, "variants": [{"is_active": True}, {"is_active": False}]},
                    {"is_active": False, "variants": [{"is_active": True}]}]
        with patch("platform_admin.services.assistant_summary.tenants_service.get_profile",
                   return_value={"settings": self.STORED}), patch(
                "platform_admin.services.assistant_summary.catalogue_service.list_catalogue",
                return_value=products):
            data = assistant_summary.summary(_settings_stub(), TENANT_A)
        self.assertEqual(data["knows"]["products"], 1)
        self.assertEqual(data["knows"]["variants"], 1)
        self.assertEqual(data["knows"]["faqs"], 1)
        self.assertEqual(data["knows"]["documents"], 1)
        self.assertTrue(data["handover"]["staff_contact"])
        self.assertEqual(data["behaves"]["name"], "Ava")
        self.assertNotIn("254700000000", json.dumps(data))

    def test_owner_bot_studio_page_shows_the_summary_and_keeps_evaluations(self):
        overview = {"versions": [], "evaluations": [], "critical_rules": [], "ranking": [],
                    "usage": {"used": 0, "cap": 3, "remaining": 3, "timezone": "UTC"},
                    "can_request": True, "outcome_labels": {}, "band_labels": {}, "categories": {}}
        summary = {"knows": {"products": 4, "variants": 9, "faqs": 2, "documents": 0, "website": False,
                             "description": None},
                   "does": {"menu_enabled": True, "menu_options": ["Browse products"], "quotations": True,
                            "payment_methods": [], "delivery": None},
                   "behaves": {"name": "Ava", "tone": None, "greeting": None},
                   "handover": {"after_tries": None, "staff_contact": True, "offline_message": None}}
        with patch("platform_admin.routes.tenant_dashboard.quality_service.overview", return_value=overview), \
                patch("platform_admin.routes.tenant_dashboard.assistant_summary.summary", return_value=summary):
            page = self._get(f"/t/{TENANT_A}/bot-quality").get_data(as_text=True)
        for text in ("What it knows", "4 products", "Browse products", "Quotations on", "Ava",
                     "Your team is notified on WhatsApp", "Request an evaluation", "Critical rules"):
            self.assertIn(text, page)

    def test_owner_bot_studio_still_renders_when_the_summary_fails(self):
        overview = {"versions": [], "evaluations": [], "critical_rules": [], "ranking": [],
                    "usage": {"used": 0, "cap": 3, "remaining": 3, "timezone": "UTC"},
                    "can_request": True, "outcome_labels": {}, "band_labels": {}, "categories": {}}
        with patch("platform_admin.routes.tenant_dashboard.quality_service.overview", return_value=overview), \
                patch("platform_admin.routes.tenant_dashboard.assistant_summary.summary",
                      side_effect=RuntimeError("db down")):
            response = self._get(f"/t/{TENANT_A}/bot-quality")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Request an evaluation", response.get_data(as_text=True))


class _settings_stub:  # noqa: N801 - minimal Settings stand-in for service calls
    app_database_url = "postgresql://unused"

    def __init__(self):
        pass


if __name__ == "__main__":
    unittest.main()
