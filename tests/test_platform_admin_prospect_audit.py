"""Prospect audit page (T1039, part 1): access, CSRF, consent, the report and privacy.

Runs against the same disposable test database as the other platform admin tests (the page reads
``public.plans``; it never writes).
"""

from __future__ import annotations

import io
import logging
import os
import re
import tempfile
import unittest
import zipfile
from unittest import mock

from saas import chat_audit_samples as samples
from test_platform_admin_app import PASSWORD, DashboardTestCase  # noqa: F401 (shared fixture)
from saas_test_support import TENANT_ONE_OWNER_USER_ID

PATH = "/prospect-audit"
CONSENT = {"consent": "yes", "chats_per_month": "300"}


def _upload_files(name=samples.UPLOAD_SAMPLE):
    return [(io.BytesIO(data), fname) for fname, data in samples.upload_sample_files(name)]


class ProspectAuditPageTests(DashboardTestCase):
    def sign_in(self):
        self.assertEqual(self.login().status_code, 302)

    def upload(self, data=None, files=None, token=True, client=None):
        client = client or self.client
        payload = dict(CONSENT if data is None else data)
        if token:
            payload["csrf_token"] = self.token(client)
        payload["chats"] = files if files is not None else _upload_files()
        return client.post(PATH, data=payload, content_type="multipart/form-data")

    # ---- access ------------------------------------------------------------------------
    def test_anonymous_is_sent_to_login(self):
        response = self.client.get(PATH)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_anonymous_cannot_post_even_with_a_token(self):
        self.client.get("/login")                       # gives the session a CSRF secret
        response = self.upload()
        self.assertIn(response.status_code, (302, 400, 403))
        self.assertNotIn(b"Prospect chat audit", response.data)

    def test_tenant_user_is_refused(self):
        with self.client.session_transaction() as session:
            session["t_user_id"] = TENANT_ONE_OWNER_USER_ID
            session["t_email"] = "owner@example.test"
            session["t_exp"] = 2 ** 40
            session["csrf_token"] = "tenant-token"
        self.assertEqual(self.client.get(PATH).status_code, 302)
        response = self.client.post(PATH, data={"csrf_token": "tenant-token", "sample": "upload"})
        self.assertIn(response.status_code, (302, 403))
        self.assertNotIn(b"Customer 1", response.data)

    def test_non_admin_account_cannot_sign_in_to_the_console(self):
        self.login(email="owner@example.com")
        self.assertEqual(self.client.get(PATH).status_code, 302)

    def test_admin_sees_the_form_how_to_and_nav_link(self):
        self.sign_in()
        html = self.client.get(PATH).get_data(as_text=True)
        self.assertIn("WhatsApp exports one chat at a time.", html)
        self.assertIn("Export chat → Without media", html)
        self.assertIn("tap the contact name → Export Chat → Without Media", html)
        self.assertIn("Send us your 10 most recent customer chats (skip family and personal "
                      "chats). Don't pick only good or bad ones; the most recent 10 give a fair "
                      "picture.", html.replace("&#39;", "'"))
        self.assertIn('name="consent"', html)
        self.assertIn('name="chats_per_month"', html)
        self.assertIn("Try with sample data: 10-chat upload", html)
        self.assertIn("Try with sample data: 90-day history", html)
        self.assertIn('value="08:00"', html)
        self.assertIn('href="/prospect-audit"', self.client.get("/tenants").get_data(as_text=True))

    def test_page_sends_no_inline_script_or_style(self):
        self.sign_in()
        response = self.client.get(PATH)
        html = response.get_data(as_text=True)
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)[^>]*>")
        self.assertNotIn(' style="', html)
        self.assertIn("script-src 'self'", response.headers["Content-Security-Policy"])

    # ---- CSRF and consent ------------------------------------------------------------------
    def test_upload_without_csrf_token_is_refused(self):
        self.sign_in()
        self.assertEqual(self.upload(token=False).status_code, 400)

    def test_upload_with_a_wrong_csrf_token_is_refused(self):
        self.sign_in()
        data = dict(CONSENT, csrf_token="nope", chats=_upload_files())
        self.assertEqual(self.client.post(PATH, data=data,
                                          content_type="multipart/form-data").status_code, 400)

    def test_sample_button_without_csrf_token_is_refused(self):
        self.sign_in()
        self.assertEqual(self.client.post(PATH, data={"sample": "upload"}).status_code, 400)

    def test_upload_needs_the_consent_box(self):
        self.sign_in()
        response = self.upload(data={"chats_per_month": "300"})
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn("permission", html)
        self.assertNotIn("data-data-note", html)         # no report was produced

    def test_upload_needs_files_and_chats_per_month(self):
        self.sign_in()
        self.assertEqual(self.upload(files=[]).status_code, 400)
        self.assertEqual(self.upload(data={"consent": "yes"}).status_code, 400)

    # ---- the report ---------------------------------------------------------------------------
    def test_upload_produces_the_report_for_the_android_sample(self):
        self.sign_in()
        response = self.upload()
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Sample &mdash; indicative", html.replace("—", "&mdash;"))
        self.assertIn("<strong>Chats:</strong> 10", html)
        self.assertIn("2025-11-03 to 2025-11-16", html)
        self.assertIn("Recommended plan: <strong>Growth</strong>", html)
        self.assertIn("8 min 30 sec", html)                # median 510 s
        self.assertIn("Print / Save as PDF", html)
        self.assertIn("data:text/csv", html)
        self.assertIn("data-leads-headline", html)           # T1058: the Hot leads section
        self.assertIn("Quotations cannot be seen in chat exports", html)
        self.assertIn('class="heat"', html)
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)[^>]*>")

    def test_upload_of_the_iphone_sample_recommends_starter(self):
        self.sign_in()
        response = self.upload(data={"consent": "yes", "chats_per_month": "150"},
                               files=_upload_files(samples.UPLOAD_SAMPLE_IPHONE))
        html = response.get_data(as_text=True)
        self.assertIn("Recommended plan: <strong>Starter</strong>", html)
        self.assertIn('data-feature="bookings"', html)

    def test_sample_buttons_render_both_reports(self):
        self.sign_in()
        up = self.post(PATH, {"sample": "upload"}).get_data(as_text=True)
        self.assertIn("fictitious data", up)
        self.assertIn("<strong>Chats:</strong> 10", up)
        hist = self.post(PATH, {"sample": "history"}).get_data(as_text=True)
        self.assertIn("Synced chat history", hist)
        self.assertIn("<strong>Chats:</strong> 300", hist)
        self.assertIn("2025-09-01 to 2025-11-29", hist)
        self.assertNotIn("Sample &mdash; indicative", hist.replace("—", "&mdash;"))

    def test_revenue_at_risk_only_with_both_inputs(self):
        self.sign_in()
        base = dict(CONSENT)
        without = self.upload(data=dict(base, aov="3500")).status_code
        self.assertEqual(without, 400)                    # only one of the two: refused
        none = self.upload(data=base).get_data(as_text=True)
        self.assertNotIn("data-revenue", none)
        both = self.upload(data=dict(base, aov="3500", conversion="20")).get_data(as_text=True)
        self.assertIn("data-revenue", both)

    def test_sample_buttons_show_revenue_at_risk_only_with_both_inputs(self):
        self.sign_in()
        for kind in ("upload", "history"):
            blank = self.post(PATH, {"sample": kind}).get_data(as_text=True)
            self.assertNotIn("data-revenue", blank, kind)
            one = self.post(PATH, {"sample": kind, "aov": "3500"})
            self.assertEqual(one.status_code, 400, kind)
            both = self.post(PATH, {"sample": kind, "aov": "3500",
                                    "conversion": "20"}).get_data(as_text=True)
            self.assertIn("data-revenue", both, kind)

    def test_skipped_customer_file_names_are_never_shown(self):
        self.sign_in()
        files = _upload_files() + [
            (io.BytesIO(b"not a chat"), "WhatsApp Chat with Alice Smith.txt")]
        html = self.upload(files=files).get_data(as_text=True)
        self.assertIn("Skipped file 1", html)
        self.assertNotIn("Alice", html)
        self.assertNotIn("Smith", html)

    def test_zip_warnings_never_show_the_zip_file_name(self):
        self.sign_in()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("_chat.txt", "x")
            zf.writestr("IMG-1.jpg", b"\xff\xd8")
        files = _upload_files() + [(io.BytesIO(buf.getvalue()),
                                    "WhatsApp Chat with Alice Smith.zip")]
        html = self.upload(files=files).get_data(as_text=True)
        self.assertIn("non-text file(s) in an uploaded zip were ignored", html)
        self.assertNotIn("Alice", html)
        self.assertNotIn("Smith", html)

    def test_bad_hours_and_options_are_form_errors_not_500s(self):
        self.sign_in()
        for extra in ({"open_0": "1", "from_0": "18:00", "to_0": "08:00"},
                      {"open_0": "1", "from_0": "xx", "to_0": "08:00"},
                      {"timezone": "Mars/Base"}, {"date_order": "ymd"},
                      {"chats_per_month": "-5"}, {"chats_per_month": "abc"}):
            response = self.upload(data=dict(CONSENT, **extra))
            self.assertEqual(response.status_code, 400, extra)
            self.assertIn("flash error", response.get_data(as_text=True))

    def test_bad_files_are_listed_never_a_500(self):
        self.sign_in()
        bad = [(io.BytesIO(b""), "empty.txt"), (io.BytesIO(b"hello world"), "notes.txt"),
               (io.BytesIO(b"x"), "photo.jpg")]
        response = self.upload(files=bad)
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn("Files that could not be read", html)
        self.assertIn("the file is empty", html)
        self.assertIn("no WhatsApp message lines found", html)
        self.assertIn("unsupported file type", html)

    def test_more_than_20_files_is_a_form_error(self):
        self.sign_in()
        many = [(io.BytesIO(b"x"), f"c{i}.txt") for i in range(21)]
        response = self.upload(files=many)
        self.assertEqual(response.status_code, 400)
        self.assertIn("at most 20 files", response.get_data(as_text=True))

    def test_oversized_upload_is_refused_with_413(self):
        self.sign_in()
        big = [(io.BytesIO(b"a" * (11 * 1024 * 1024)), "big.txt")]
        self.assertEqual(self.upload(files=big).status_code, 413)

    def test_a_valid_upload_over_the_old_1mb_cap_is_accepted(self):
        self.sign_in()
        chat = "\n".join(f"03/11/2025, 09:{i % 60:02d} - Fake Customer: line {i}"
                         for i in range(40000))
        chat = "03/11/2025, 08:00 - Biz: hi\n" + chat
        self.assertGreater(len(chat), 1024 * 1024)
        plain = [(io.BytesIO(chat.encode()), "WhatsApp Chat with Fake Customer.txt")]
        import werkzeug.formparser as formparser
        with mock.patch.object(formparser, "default_stream_factory",
                               side_effect=AssertionError("spooled to a temp file")) as spool:
            response = self.upload(files=plain)
        self.assertEqual(response.status_code, 200)       # over the old 1 MB cap, still analysed
        self.assertIn("<strong>Chats:</strong> 1", response.get_data(as_text=True))
        spool.assert_not_called()                          # server kept the upload in memory

    def test_anonymous_large_upload_keeps_the_1mb_cap(self):
        data = {"csrf_token": "x", "chats": (io.BytesIO(b"a" * (2 * 1024 * 1024)), "a.txt")}
        self.assertEqual(self.client.post(PATH, data=data,
                                          content_type="multipart/form-data").status_code, 413)

    # ---- privacy ------------------------------------------------------------------------------
    def test_report_redacts_contact_details_and_names_customers_generically(self):
        self.sign_in()
        html = self.upload().get_data(as_text=True)
        for secret in ("0712 345 678", "QJK7X8Y2ZP", "jane.doe@example.com", "Fake Customer",
                       "WhatsApp Chat with"):
            self.assertNotIn(secret, html)
        self.assertRegex(html, r"Customer \d+:")
        csv_href = re.search(r'href="data:text/csv;charset=utf-8,([^"]+)"', html).group(1)
        from urllib.parse import unquote
        csv_text = unquote(csv_href)
        self.assertTrue(csv_text.startswith("section,metric,value"))
        self.assertNotIn("Customer 1:", csv_text)
        for secret in ("0712", "QJK7", "jane.doe", "Fake"):
            self.assertNotIn(secret, csv_text)

    def test_no_message_text_in_logs(self):
        self.sign_in()
        with self.assertLogs(level=logging.DEBUG) as captured:
            logging.getLogger("platform_admin.prospect_audit").info("sentinel")
            self.upload()
            self.post(PATH, {"sample": "history"})
        joined = "\n".join(captured.output)
        for text in ("how much is a 2kg birthday cake", "Mko wapi", "Fake Customer",
                     "QJK7X8Y2ZP", "0712 345 678", "mpesa"):
            self.assertNotIn(text, joined)
        self.assertIn("prospect audit: source=upload", joined)

    def test_analysis_writes_nothing_to_disk_and_nothing_to_the_database(self):
        self.sign_in()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"TMPDIR": tmp}), \
                mock.patch.object(tempfile, "tempdir", tmp):
            before = _snapshot(tmp)
            self.upload()
            self.post(PATH, {"sample": "history"})
            self.assertEqual(_snapshot(tmp), before)
        counts = _row_counts()
        self.upload()
        self.assertEqual(_row_counts(), counts)

    def test_the_plan_read_is_read_only(self):
        from platform_admin.services import prospect_audit as svc
        seen: list[str] = []
        real = svc.db.connection

        class Spy:
            def __init__(self, conn): self.conn = conn
            def __getattr__(self, name): return getattr(self.conn, name)
            def cursor(self):
                inner = self.conn.cursor()
                outer = self

                class C:
                    def __enter__(s): inner.__enter__(); return s
                    def __exit__(s, *a): return inner.__exit__(*a)
                    def execute(s, sql, *args):
                        seen.append(sql)
                        return inner.execute(sql, *args)
                    def __getattr__(s, n): return getattr(inner, n)
                return C()

        import contextlib

        @contextlib.contextmanager
        def spy(url=None):
            with real(url) as conn:
                yield Spy(conn)

        with mock.patch.object(svc.db, "connection", spy):
            self.sign_in()
            self.upload()
        self.assertEqual(seen[0], "set transaction read only")
        self.assertTrue(all(s.lstrip().lower().startswith(("set transaction", "select"))
                            for s in seen), seen)

    def test_plan_prices_come_from_the_database(self):
        self.sign_in()
        html = self.upload().get_data(as_text=True)
        # The page shows what public.plans holds (the owner changes list prices there), which
        # need not equal the in-code defaults, so compare against the database row.
        from saas_test_support import _connect
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("select monthly_price from public.plans where code = 'growth'")
                growth_price = cursor.fetchone()[0]
        finally:
            conn.close()
        self.assertIn("KES {:,.0f}".format(growth_price), html)
        with mock.patch("platform_admin.services.prospect_audit.load_plans", return_value=[]):
            html = self.upload().get_data(as_text=True)
        self.assertIn("unavailable", html)
        self.assertNotIn("Recommended plan", html)


def _snapshot(path):
    return sorted(os.path.join(root, f) for root, _d, files in os.walk(path) for f in files)


def _row_counts():
    from saas_test_support import _connect
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute("select (select count(*) from public.audit_log), "
                           "(select count(*) from public.tenants), "
                           "(select count(*) from public.plans), "
                           "(select count(*) from public.subscriptions)")
            return cursor.fetchone()
    finally:
        conn.close()


if __name__ == "__main__":
    unittest.main()
