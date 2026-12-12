"""T1026 performance changes: gzip, bounded list pages, Procfile and polling backoff.

All data is fake; nothing here touches a database.
"""

import gzip
import pathlib
import unittest
import uuid
from unittest.mock import patch

from flask import Flask, jsonify

from platform_admin import compression
from tests.test_tenant_auth import TENANT_A, _TenantAppTestCase

ROOT = pathlib.Path(__file__).resolve().parent.parent
ROUTES = "platform_admin.routes.tenant_dashboard"


def _compressing_app():
    app = Flask(__name__)
    compression.init_app(app)

    @app.get("/big")
    def big():
        return "<p>" + "hello " * 400 + "</p>"

    @app.get("/small")
    def small():
        return "ok"

    @app.get("/json")
    def as_json():
        return jsonify(rows=["x" * 50] * 30)

    @app.get("/bin")
    def binary():
        return app.response_class(b"\x00" * 2000, mimetype="application/octet-stream")

    return app


class CompressionTests(unittest.TestCase):
    def setUp(self):
        self.client = _compressing_app().test_client()

    def get(self, path, encoding="gzip"):
        headers = {"Accept-Encoding": encoding} if encoding is not None else {}
        return self.client.get(path, headers=headers)

    def test_large_html_is_gzipped_and_round_trips(self):
        response = self.get("/big")
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertIn("Accept-Encoding", response.headers["Vary"])
        self.assertEqual(gzip.decompress(response.data).decode(), "<p>" + "hello " * 400 + "</p>")
        self.assertEqual(int(response.headers["Content-Length"]), len(response.data))
        self.assertLess(len(response.data), 200)

    def test_json_is_gzipped(self):
        self.assertEqual(self.get("/json").headers.get("Content-Encoding"), "gzip")

    def test_no_compression_without_accept_encoding_or_when_refused(self):
        for value in (None, "identity", "br", "gzip;q=0"):
            with self.subTest(value=value):
                response = self.get("/big", value)
                self.assertNotIn("Content-Encoding", response.headers)
                self.assertTrue(response.data.startswith(b"<p>hello"))

    def test_small_and_binary_responses_are_left_alone(self):
        self.assertNotIn("Content-Encoding", self.get("/small").headers)
        self.assertNotIn("Content-Encoding", self.get("/bin").headers)

    def test_errors_and_head_are_not_compressed(self):
        self.assertNotIn("Content-Encoding", self.get("/missing").headers)
        head = self.client.head("/big", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", head.headers)

    def test_accepts_gzip_parsing(self):
        for header, expected in (("gzip", True), ("deflate, gzip;q=0.5", True), ("x-gzip", True),
                                 ("gzip;q=0", False), ("", False), ("br", False)):
            with self.subTest(header=header):
                self.assertEqual(compression.accepts_gzip(header), expected)

    def test_real_app_static_css_is_compressed_and_pages_stay_no_store(self):
        from platform_admin.app import create_app  # noqa: PLC0415
        from tests.test_tenant_auth import _settings  # noqa: PLC0415

        client = create_app(_settings()).test_client()
        css = client.get("/static/app.css", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(css.status_code, 200)
        self.assertEqual(css.headers.get("Content-Encoding"), "gzip")
        plain = client.get("/static/app.css")
        self.assertEqual(gzip.decompress(css.data), plain.data)
        self.assertLess(len(css.data), len(plain.data) / 2)
        page = client.get("/t/login", headers={"Accept-Encoding": "gzip"})
        self.assertIn("no-store", page.headers.get("Cache-Control", ""))


class PaginationTests(_TenantAppTestCase):
    def setUp(self):
        super().setUp()
        self._seed_tenant_session()

    def _member(self):
        return patch("saas.tenant_membership.membership_for", return_value={"role": "owner"})

    def test_quotations_request_one_page_plus_one_and_link_next(self):
        rows = [self._quote(i) for i in range(26)]  # service returned page + 1
        with self._member(), patch(
            f"{ROUTES}.quotations_service.list_quotations", return_value=rows
        ) as listing:
            html = self.client.get(f"/t/{TENANT_A}/quotations?page=2").get_data(as_text=True)
        listing.assert_called_once()
        self.assertEqual(listing.call_args.kwargs, {"limit": 26, "offset": 25})
        self.assertIn("Q-24", html)
        self.assertNotIn("Q-25", html)  # the look-ahead row is never rendered
        self.assertIn("page=3", html)
        self.assertIn("page=1", html)

    def test_catalogue_last_page_has_no_next_link_and_bad_page_is_page_one(self):
        with self._member(), patch(
            f"{ROUTES}.catalogue_service.list_catalogue", return_value=[]
        ) as listing:
            html = self.client.get(f"/t/{TENANT_A}/catalogue?page=abc").get_data(as_text=True)
        self.assertEqual(listing.call_args.kwargs, {"limit": 26, "offset": 0})
        self.assertNotIn("rel=\"next\"", html)
        self.assertNotIn("rel=\"prev\"", html)

    @staticmethod
    def _quote(i):
        return {"id": str(uuid.uuid4()), "quotation_number": f"Q-{i}", "customer_name": "Fake",
                "customer_wa_id": "000", "customer_contact": None, "issue_date": "2026-01-01",
                "currency": "KES", "total": 10, "lifecycle": "generated",
                "lifecycle_label": "Generated", "delivery": {}}


class ServiceSqlTests(unittest.TestCase):
    """The paged SQL stays tenant-scoped and bounded (no database needed)."""

    def test_paged_catalogue_sql_is_scoped_bounded_and_loads_only_page_variants(self):
        from saas.tenant_admin import TenantAdmin  # noqa: PLC0415

        calls = []

        class Cursor:
            description = [type("C", (), {"name": "id"})()]

            def execute(self, sql, params=()):
                calls.append((sql, params))

            def fetchall(self):
                return [(1,)] if len(calls) == 1 else []

        admin = TenantAdmin.__new__(TenantAdmin)
        admin._cursor = Cursor()
        admin.list_catalogue(limit=25, offset=50)
        products_sql, products_params = calls[0]
        variants_sql, variants_params = calls[1]
        self.assertIn("tenant_id = app.current_tenant_id()", products_sql)
        self.assertIn("limit %s offset %s", products_sql)
        self.assertEqual(products_params, (25, 50))
        self.assertIn("tenant_id = app.current_tenant_id()", variants_sql)
        self.assertIn("product_id = any(%s)", variants_sql)
        self.assertEqual(variants_params, ([1],))


class QuotationServicePagingTests(unittest.TestCase):
    """The real list_quotations/delivery_overview code paths with a recording cursor."""

    TENANT = "11111111-1111-1111-1111-111111111111"

    def _run(self, **paging):
        import contextlib  # noqa: PLC0415
        from datetime import date  # noqa: PLC0415
        from types import SimpleNamespace  # noqa: PLC0415

        from platform_admin.services import quotations as service  # noqa: PLC0415

        executed = []
        ids = [str(uuid.uuid4()) for _ in range(3)]
        cols = ["id", "quotation_number", "customer_name", "customer_contact", "customer_wa_id",
                "source", "issue_date", "expiry_date", "currency", "total", "created_at",
                "status", "has_document"]

        class Cursor:
            description = [SimpleNamespace(name=c) for c in cols]

            def __init__(self):
                self._last = ""

            def execute(self, sql, params=()):
                self._last = sql
                executed.append((sql, params))

            def fetchall(self):
                if "from public.quotations q" in self._last:
                    return [(i, f"Q-{n}", "Fake", None, "000", "x", date(2026, 1, 1),
                             date(2099, 1, 1), "KES", 10, None, "issued", False)
                            for n, i in enumerate(ids)]
                return []

        @contextlib.contextmanager
        def fake_transaction(tenant_id, url):
            yield Cursor()

        settings = SimpleNamespace(app_database_url="postgresql://fake")
        with patch.object(service, "tenant_transaction", fake_transaction), patch(
            "saas.quotations.tenant_transaction", fake_transaction
        ):
            rows = service.list_quotations(settings, self.TENANT, **paging)
        return rows, executed, ids

    def test_paged_listing_binds_limit_offset_and_enriches_only_that_page(self):
        rows, executed, ids = self._run(limit=26, offset=25)
        listing_sql, listing_params = executed[0]
        self.assertIn("q.tenant_id = app.current_tenant_id()", listing_sql)
        self.assertIn("limit %s offset %s", listing_sql)
        self.assertEqual(listing_params, (26, 25))
        delivery_sql, delivery_params = executed[1]
        self.assertIn("d.tenant_id = app.current_tenant_id()", delivery_sql)
        self.assertEqual(delivery_params, (ids, ids))  # only the returned page's ids
        self.assertEqual([r["id"] for r in rows], ids)
        self.assertTrue(all("lifecycle" in r and "delivery" in r for r in rows))

    def test_unpaged_listing_has_no_limit_and_overview_covers_whole_tenant(self):
        _rows, executed, _ids = self._run()
        self.assertNotIn("limit %s", executed[0][0])
        self.assertEqual(executed[0][1], ())
        self.assertEqual(executed[1][1], (None, None))

    def test_limit_and_offset_are_clamped(self):
        _rows, executed, _ids = self._run(limit=0, offset=-5)
        self.assertEqual(executed[0][1], (1, 0))


try:
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url,
    )
except ImportError:  # pragma: no cover - run as a script
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url,
    )


class PagedCatalogueDatabaseTests(SaasDatabaseTestCase):
    """Real schema and RLS (skipped without a test database)."""

    def _admin(self, tenant_id):
        from saas.tenant_admin import tenant_admin  # noqa: PLC0415
        return tenant_admin(tenant_id, app_backend_test_url())

    def test_pages_partition_the_full_catalogue_in_order_with_their_variants(self):
        with self._admin(TENANT_ONE_ID) as admin:
            full = admin.list_catalogue()
            pages = [admin.list_catalogue(limit=4, offset=o) for o in (0, 4, 8, 12)]
        paged = [p for page in pages for p in page]
        self.assertEqual(len(full), 11)
        self.assertEqual([len(p) for p in pages], [4, 4, 3, 0])
        self.assertEqual(sorted(str(p["id"]) for p in paged), sorted(str(p["id"]) for p in full))
        by_id = {str(p["id"]): p for p in full}
        for product in paged:
            self.assertEqual(product["variants"], by_id[str(product["id"])]["variants"])
            self.assertTrue(product["variants"])

    def test_a_page_never_includes_another_tenants_rows(self):
        with self._admin(TENANT_ONE_ID) as one, self._admin(TENANT_TWO_ID) as two:
            ids_one = {str(p["id"]) for p in one.list_catalogue(limit=100)}
            ids_two = {str(p["id"]) for p in two.list_catalogue(limit=100)}
        self.assertFalse(ids_one & ids_two)


class DeploymentAndScriptTests(unittest.TestCase):
    def test_procfile_uses_threaded_workers_and_keeps_timeout(self):
        line = (ROOT / "Procfile").read_text()
        for needle in ("--worker-class gthread", "--threads", "--timeout 120",
                       "platform_admin.railway_app:app"):
            self.assertIn(needle, line)

    def test_inbox_polling_backs_off_and_resets(self):
        script = (ROOT / "platform_admin/static/inbox.js").read_text()
        self.assertIn("INTERVAL = 3000", script)
        self.assertIn("MAX_INTERVAL = 10000", script)
        self.assertNotIn("setInterval(poll", script)
        self.assertIn("quiet = 0", script)


if __name__ == "__main__":
    unittest.main()



class _FakeRaw:
    def __init__(self):
        self.closed = False
        self.broken = False
        self.autocommit = False
        self.read_only = False
        self.isolation_level = None
        self.rollbacks = 0
        self.commits = 0
        self.fail_execute = False

        class _Info:
            transaction_status = 0

        self.info = _Info()

    def rollback(self):
        self.rollbacks += 1

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True

    def cursor(self):
        raw = self

        class _Cur:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

            def execute(self_inner, *a):
                if raw.fail_execute:
                    raise RuntimeError("dead")

        return _Cur()


class ConnectionReuseTests(unittest.TestCase):
    def setUp(self):
        from saas import db

        self.db = db
        db._idle.clear()
        self.made = []

        def fake_connect_as(url, role):
            raw = _FakeRaw()
            self.made.append((url, role, raw))
            return raw

        patcher = patch.object(db, "_connect_as", fake_connect_as)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(db._idle.clear)

    def test_disabled_by_default_returns_raw_connection(self):
        with patch.dict("os.environ", {"DB_POOL_MAX_IDLE": "0"}):
            conn = self.db._acquire("u", "app_backend")
        self.assertIsInstance(conn, _FakeRaw)

    def test_close_parks_and_reuse_skips_new_connect(self):
        with patch.dict("os.environ", {"DB_POOL_MAX_IDLE": "2"}):
            first = self.db._acquire("u", "app_backend")
            first.close()
            first.close()  # idempotent
            self.assertEqual(self.made[0][2].rollbacks, 1)
            second = self.db._acquire("u", "app_backend")
            self.assertEqual(len(self.made), 1)
            self.assertIs(second._raw, self.made[0][2])

    def test_roles_and_urls_never_share_connections(self):
        with patch.dict("os.environ", {"DB_POOL_MAX_IDLE": "2"}):
            self.db._acquire("u", "app_backend").close()
            self.db._acquire("u", "saas_platform_admin")
            self.db._acquire("other", "app_backend")
        self.assertEqual(len(self.made), 3)

    def test_idle_bound_and_unclean_connections_are_closed(self):
        with patch.dict("os.environ", {"DB_POOL_MAX_IDLE": "1"}):
            a = self.db._acquire("u", "app_backend")
            b = self.db._acquire("u", "app_backend")
            a.close()
            b.close()
            self.assertTrue(self.made[1][2].closed)
            c = self.db._acquire("u", "app_backend")
            c._raw.info.transaction_status = 2  # stuck in a transaction -> not reusable
            c.close()
            self.assertTrue(c._raw.closed)

    def test_dead_idle_connection_is_replaced_and_context_manager_commits(self):
        with patch.dict("os.environ", {"DB_POOL_MAX_IDLE": "2"}):
            self.db._acquire("u", "app_backend").close()
            self.made[0][2].fail_execute = True
            with self.db._acquire("u", "app_backend") as conn:
                self.assertIsNot(conn._raw, self.made[0][2])
            self.assertTrue(self.made[0][2].closed)
            self.assertEqual(conn._raw.commits, 1)

    def test_expired_idle_connection_is_not_reused(self):
        with patch.dict("os.environ", {"DB_POOL_MAX_IDLE": "2", "DB_POOL_MAX_AGE": "-1"}):
            self.db._acquire("u", "app_backend").close()
            self.db._acquire("u", "app_backend")
        self.assertEqual(len(self.made), 2)


class StreamedCompressionTests(unittest.TestCase):
    def test_streamed_text_response_is_not_buffered(self):
        app = Flask(__name__)
        compression.init_app(app)
        consumed = []

        @app.get("/stream")
        def stream():
            def gen():
                for _ in range(5):
                    consumed.append(1)
                    yield "chunk " * 200

            return app.response_class(gen(), mimetype="text/plain")

        response = app.test_client().get(
            "/stream", headers={"Accept-Encoding": "gzip"}, buffered=False
        )
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertLess(len(consumed), 5)  # middleware did not drain the generator
        response.close()
