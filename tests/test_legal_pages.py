"""Public legal pages (privacy, terms, data deletion) needed for Meta App Review.

No database is touched: the pages are static and must work signed out.
"""

from __future__ import annotations

import re

from platform_admin.routes.legal import OPERATOR
from test_tenant_auth import _TenantAppTestCase

PAGES = {
    "/privacy": "Privacy Policy",
    "/terms": "Terms of Service",
    "/data-deletion": "Data deletion",
}


class LegalPagesTests(_TenantAppTestCase):
    def test_pages_are_public_and_complete(self):
        for path, title in PAGES.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                page = response.get_data(as_text=True)
                self.assertIn(f"<h1>{title}</h1>", page)
                self.assertIn(OPERATOR["legal_name"], page)
                self.assertIn(OPERATOR["email"], page)
                self.assertIn(OPERATOR["phone"], page)
                self.assertIn("Nairobi", page)
                self.assertIn("Effective", page)
                # every legal page links to the other two
                for other in PAGES:
                    self.assertIn(f'href="{other}"', page)
                self.assertIn('aria-current="page"', page)

    def test_pages_do_not_leak_a_signed_in_session(self):
        self._seed_tenant_session()
        for path in PAGES:
            with self.subTest(path=path):
                page = self.client.get(path).get_data(as_text=True)
                self.assertNotIn("member@example.test", page)

    def test_pages_keep_the_strict_security_headers(self):
        response = self.client.get("/privacy")
        csp = response.headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("connect.facebook.net", csp)
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertNotIn("<script", response.get_data(as_text=True))

    def test_privacy_names_every_data_processor(self):
        page = self.client.get("/privacy").get_data(as_text=True)
        for processor in ("Meta Platforms", "OpenAI", "Supabase", "Railway", "Resend"):
            self.assertIn(processor, page)
        self.assertIn("Data Protection Act", page)

    def test_data_deletion_explains_how_to_ask(self):
        page = self.client.get("/data-deletion").get_data(as_text=True)
        self.assertIn(f"mailto:{OPERATOR['email']}?subject=Data%20deletion%20request", page)
        self.assertIn("30 days", page)
        self.assertIn("Business integrations", page)

    def test_sign_in_pages_link_to_the_legal_pages(self):
        for path in ("/login", "/t/login"):
            with self.subTest(path=path):
                page = self.client.get(path).get_data(as_text=True)
                for legal in PAGES:
                    self.assertIn(f'href="{legal}"', page)

    def test_no_inline_style_or_script(self):
        # strict CSP: no inline handlers or style attributes on these pages
        for path in PAGES:
            page = self.client.get(path).get_data(as_text=True)
            self.assertIsNone(re.search(r"\son[a-z]+=|\sstyle=", page), path)

    def test_contact_details_are_real_values(self):
        email, phone = OPERATOR["email"], OPERATOR["phone_href"]
        self.assertRegex(email, r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")
        self.assertRegex(phone, r"^\+\d{10,15}$")
        for value in OPERATOR.values():
            text = " ".join(value) if isinstance(value, tuple) else value
            self.assertNotRegex(text, r"[<>]|placeholder|example\.|TODO", text)


class BusinessPageTests(_TenantAppTestCase):
    """/b/<slug> is the fallback catalogue item link (T1076): public, static, no tenant data."""

    def test_business_page_is_served_without_signing_in(self):
        response = self.client.get("/b/test-bakery")
        self.assertEqual(response.status_code, 200)
        self.assertIn("noindex", response.headers.get("X-Robots-Tag", ""))
        self.assertIn("WhatsApp", response.get_data(as_text=True))

    def test_bad_slugs_are_not_found(self):
        for slug in ("ab", "-bad-slug", "Bad_Slug", "x" * 41):
            with self.subTest(slug=slug):
                self.assertEqual(self.client.get(f"/b/{slug}").status_code, 404)
