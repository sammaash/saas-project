"""T1026 performance changes: gzip, bounded list pages, Procfile and polling backoff.

All data is fake; nothing here touches a database.
"""

import gzip
import pathlib
import unittest
import uuid
from unittest.mock import patch

from flask import Flask, jsonify, request

from platform_admin import compression
from tests.test_tenant_auth import TENANT_A, _TenantAppTestCase

ROOT = pathlib.Path(__file__).resolve().parent.parent
ROUTES = "platform_admin.routes.tenant_dashboard"


def _compressing_app():
    """A tiny app with a real static folder plus dynamic routes (which must stay uncompressed)."""
    import tempfile  # noqa: PLC0415

    folder = tempfile.mkdtemp(prefix="t1026-static-")
    (pathlib.Path(folder) / "big.css").write_text("body{color:red}\n" * 400, encoding="utf-8")
    (pathlib.Path(folder) / "small.css").write_text("a{}", encoding="utf-8")
    (pathlib.Path(folder) / "blob.bin").write_bytes(b"\x00" * 2000)
    app = Flask(__name__, static_folder=folder, static_url_path="/static")
    app.secret_key = "test-only"
    compression.init_app(app)

    @app.get("/big")
    def big():
        return "<p>" + "hello " * 400 + "</p>"

    @app.get("/json")
    def as_json():
        return jsonify(rows=["x" * 50] * 30)

    @app.get("/page-with-token")
    def page_with_token():
        from flask import session  # noqa: PLC0415
        session["csrf_token"] = "s3cr3t-token-value"
        reflected = request.args.get("q", "")
        return f"<form><input name=csrf_token value={session['csrf_token']}></form>{reflected}" * 40

    return app


class CompressionTests(unittest.TestCase):
    def setUp(self):
        self.client = _compressing_app().test_client()

    def get(self, path, encoding="gzip"):
        headers = {"Accept-Encoding": encoding} if encoding is not None else {}
        return self.client.get(path, headers=headers)

    def test_large_static_text_is_gzipped_and_round_trips(self):
        response = self.get("/static/big.css")
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertIn("Accept-Encoding", response.headers["Vary"])
        self.assertEqual(gzip.decompress(response.data).decode(), "body{color:red}\n" * 400)
        self.assertEqual(int(response.headers["Content-Length"]), len(response.data))
        self.assertLess(len(response.data), 200)

    def test_dynamic_html_and_json_are_never_compressed(self):
        """BREACH: a page with a secret next to reflected input must not be compressed."""
        for path in ("/big", "/json", "/page-with-token?q=csrf_token%20value%3Ds3"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Content-Encoding", response.headers)

    def test_dynamic_response_length_does_not_depend_on_guessing_the_secret(self):
        """With no compression the body length is independent of how well a guess matches."""
        right = self.get("/page-with-token?q=value%3Ds3cr3t-token-value")
        wrong = self.get("/page-with-token?q=value%3DXXXXXXXXXXXXXXXXXX")
        self.assertEqual(len(right.data), len(wrong.data))

    def test_no_compression_without_accept_encoding_or_when_refused(self):
        for value in (None, "identity", "br", "gzip;q=0"):
            with self.subTest(value=value):
                response = self.get("/static/big.css", value)
                self.assertNotIn("Content-Encoding", response.headers)
                self.assertTrue(response.data.startswith(b"body{color:red}"))

    def test_small_and_binary_static_files_are_left_alone(self):
        self.assertNotIn("Content-Encoding", self.get("/static/small.css").headers)
        self.assertNotIn("Content-Encoding", self.get("/static/blob.bin").headers)

    def test_errors_and_head_are_not_compressed(self):
        self.assertNotIn("Content-Encoding", self.get("/static/missing.css").headers)
        head = self.client.head("/static/big.css", headers={"Accept-Encoding": "gzip"})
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
        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page.headers.get("Cache-Control", ""))
        self.assertIn("csrf_token", page.get_data(as_text=True))  # a real page with the token...
        self.assertNotIn("Content-Encoding", page.headers)       # ...is never compressed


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
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url, as_superuser,
        require_test_database_url,
    )
except ImportError:  # pragma: no cover - run as a script
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url, as_superuser,
        require_test_database_url,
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
    def test_procfile_defaults_to_the_pre_t1026_worker_model(self):
        # r5: one thread per worker by default (gunicorn's sync worker, exactly as before T1026);
        # threads are opt-in and must come with DB_POOL_MAX_IDLE (see railway_app and the runbook).
        line = (ROOT / "Procfile").read_text()
        for needle in ("--threads ${GUNICORN_THREADS:-1}", "--workers ${WEB_CONCURRENCY:-2}",
                       "--timeout 120", "platform_admin.railway_app:app"):
            self.assertIn(needle, line)
        self.assertNotIn("--worker-class", line)
        self.assertNotIn("GUNICORN_THREADS:-4", line)

    def test_threads_without_connection_reuse_are_warned_about_at_startup(self):
        text = (ROOT / "platform_admin/railway_app.py").read_text(encoding="utf-8")
        self.assertIn("_threads > 1 and _reuse < 1", text)
        self.assertIn("DB_POOL_MAX_IDLE", text)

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


# ---------------------------------------------------------------------------
# Revision 3: tenant shell profile cache (P1-4) and the cheaper unread predicate (P0-1)
# ---------------------------------------------------------------------------

TENANT_B = "22222222-2222-4222-8222-222222222222"


def _profile(name, zone):
    return {"tenant": {"id": TENANT_A, "name": name}, "settings": {"timezone": zone}}


class ShellProfileCacheTests(unittest.TestCase):
    """One profile read serves the app-bar name and the display timezone, per tenant."""

    def setUp(self):
        from platform_admin.routes import tenant_dashboard  # noqa: PLC0415
        self.td = tenant_dashboard
        self.td.invalidate_shell_profile()
        self.addCleanup(self.td.invalidate_shell_profile)
        self.settings = object()

    def _get(self, tenant_id, profile):
        with patch(f"{ROUTES}.tenants_service.get_profile", return_value=profile) as reader:
            value = self.td._shell_profile(self.settings, tenant_id)
        return value, reader.call_count

    def test_second_lookup_within_ttl_does_not_read_the_database(self):
        first, reads_one = self._get(TENANT_A, _profile("Parts Co", "Africa/Nairobi"))
        second, reads_two = self._get(TENANT_A, _profile("Changed", "UTC"))
        self.assertEqual((reads_one, reads_two), (1, 0))
        self.assertEqual(first, {"name": "Parts Co", "timezone": "Africa/Nairobi"})
        self.assertEqual(second, first)

    def test_entries_are_keyed_by_tenant_and_never_cross(self):
        self._get(TENANT_A, _profile("Tenant A", "Africa/Nairobi"))
        other, reads = self._get(TENANT_B, _profile("Tenant B", "UTC"))
        self.assertEqual(reads, 1)
        self.assertEqual(other, {"name": "Tenant B", "timezone": "UTC"})
        again, reads = self._get(TENANT_A, _profile("ignored", "ignored"))
        self.assertEqual((again["name"], reads), ("Tenant A", 0))

    def test_cache_holds_display_fields_only(self):
        profile = _profile("Parts Co", "Africa/Nairobi")
        profile["tenant"]["owner_email"] = "secret@example.invalid"
        profile["settings"]["configuration"] = {"api_key": "x"}
        value, _ = self._get(TENANT_A, profile)
        self.assertEqual(set(value), {"name", "timezone"})

    def test_expiry_and_invalidation_force_a_fresh_read(self):
        self._get(TENANT_A, _profile("Old", "UTC"))
        self.td.invalidate_shell_profile(TENANT_A)
        value, reads = self._get(TENANT_A, _profile("New", "UTC"))
        self.assertEqual((value["name"], reads), ("New", 1))
        with patch(f"{ROUTES}._NAME_TTL_SECONDS", -1):
            value, reads = self._get(TENANT_A, _profile("Newer", "UTC"))
        self.assertEqual((value["name"], reads), ("Newer", 1))

    def test_a_failed_read_is_not_cached(self):
        with patch(f"{ROUTES}.tenants_service.get_profile", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                self.td._shell_profile(self.settings, TENANT_A)
        value, reads = self._get(TENANT_A, _profile("Back", "UTC"))
        self.assertEqual((value["name"], reads), ("Back", 1))

    def test_blank_name_and_missing_timezone_fall_back(self):
        value, _ = self._get(TENANT_A, {"tenant": {"name": "  "}, "settings": {}})
        self.assertEqual(value, {"name": "Your business", "timezone": None})


class ShellProfilePageTests(_TenantAppTestCase):
    """A rendered inbox page reads the tenant profile once (it used to read it twice)."""

    def setUp(self):
        super().setUp()
        self._seed_tenant_session()

    def test_inbox_page_reads_the_profile_once_for_name_and_timezone(self):
        with patch("saas.tenant_membership.membership_for", return_value={"role": "owner"}), \
                patch(f"{ROUTES}.tenants_service.get_profile",
                      return_value=_profile("Parts Co", "Africa/Nairobi")) as reader, \
                patch(f"{ROUTES}.customers_service.inbox_threads", return_value=([], 0)), \
                patch(f"{ROUTES}.customers_service.inbox_signature", return_value="sig"), \
                patch(f"{ROUTES}.customers_service.inbox_counts",
                      return_value={"total": 0, "archived": 0, "unread": 0}), \
                patch(f"{ROUTES}.customers_service.channel_summary", return_value=[]):
            response = self.client.get(f"/t/{TENANT_A}/inbox")
            self.client.get(f"/t/{TENANT_A}/inbox")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Parts Co", response.get_data(as_text=True))
        self.assertEqual(reader.call_count, 1)

    def test_admin_profile_save_invalidates_the_tenant_shell_cache(self):
        from platform_admin.routes import tenant_dashboard  # noqa: PLC0415
        source = (ROOT / "platform_admin" / "routes" / "__init__.py").read_text()
        block = source[source.index("def tenant_profile("):source.index("RULES_SECTION_AREA")]
        self.assertIn("invalidate_shell_profile(tenant[\"id\"])", block)
        self.assertTrue(callable(tenant_dashboard.invalidate_shell_profile))


class UnreadPredicateSqlTests(unittest.TestCase):
    """Structure of the badge / "unread" filter predicate (no database needed)."""

    def test_predicate_is_tenant_scoped_bounded_and_read_only(self):
        from platform_admin.services import customers  # noqa: PLC0415
        sql = customers._UNREAD_EXISTS_SQL.format(conv="c").lower()
        self.assertIn("um.tenant_id = app.current_tenant_id()", sql)
        self.assertIn("um.conversation_id = c.id", sql)
        self.assertIn("limit 1", sql)
        self.assertIn("order by um.received_at desc, (um.direction = 'outbound') desc", sql)
        for word in ("insert ", "update ", "delete ", "create "):
            self.assertNotIn(word, sql)

    def test_badge_and_unread_view_use_the_new_predicate(self):
        source = (ROOT / "platform_admin" / "services" / "customers.py").read_text()
        self.assertIn('unread_exists=_unread_predicate(use_marks, use_read=use_read)', source)
        self.assertIn('waiting = _unread_predicate(False, "c", use_read=use_read)', source)


class UnreadPredicateDifferentialTests(SaasDatabaseTestCase):
    """The production unread predicates, old (count) and new (newest message), run on the same
    randomized message sets - timestamp ties, inbound-only, outbound-only, no messages - must
    select exactly the same conversations. Uses a temp table, so no tenant data is touched."""

    def test_old_and_new_unread_predicates_select_identical_conversations(self):
        import random  # noqa: PLC0415
        from platform_admin.services import customers  # noqa: PLC0415

        tenant = TENANT_ONE_ID

        def localize(sql):
            return (sql.replace("public.messages", "pg_temp.t1026_messages")
                       .replace("app.current_tenant_id()", "%(tenant)s::uuid"))

        old_sql = localize(customers._UNREAD_COUNT_SQL.format(conv="cv")) + " > 0"
        new_sql = localize(customers._UNREAD_EXISTS_SQL.format(conv="cv"))
        rng = random.Random(1026)
        rows = []
        for conv in range(1500):
            conv_id = str(uuid.UUID(int=conv + 1))
            shape = conv % 5
            for _ in range(rng.randint(0, 6)):
                direction = rng.choice(("inbound", "outbound"))
                if shape == 1:
                    direction = "inbound"
                elif shape == 2:
                    direction = "outbound"
                rows.append((conv_id, direction, rng.randint(0, 4)))  # few minutes: many ties
            if shape == 3:  # an exact inbound/outbound tie at the newest timestamp
                rows += [(conv_id, "inbound", 9), (conv_id, "outbound", 9)]
        with self.superuser() as cursor:
            cursor.execute(
                "create temp table t1026_messages (conversation_id uuid, tenant_id uuid, "
                "direction text, received_at timestamptz not null, payload jsonb) on commit drop")
            cursor.executemany(
                "insert into pg_temp.t1026_messages values "
                "(%s, %s, %s, timestamptz '2026-01-01' + %s * interval '1 minute', null)",
                [(c, tenant, d, m) for c, d, m in rows])
            cursor.execute(
                f"""
                with cv as (select uuid_in(lpad(to_hex(g), 32, '0')::cstring) as id
                            from generate_series(1, 1501) g)
                select count(*),
                       count(*) filter (where coalesce({old_sql}, false)),
                       count(*) filter (where coalesce({new_sql}, false)),
                       count(*) filter (where coalesce({old_sql}, false)
                                        is distinct from coalesce({new_sql}, false))
                from cv
                """,
                {"tenant": tenant},
            )
            total, old_unread, new_unread, mismatches = cursor.fetchone()
        self.assertEqual(total, 1501)
        self.assertGreater(old_unread, 100)
        self.assertEqual(old_unread, new_unread)
        self.assertEqual(mismatches, 0)


class ListPageWeightBudgetTests(_TenantAppTestCase):
    """T1025/T1026 budget: a list page stays under 100 KB of HTML however big the tenant is."""

    BUDGET = 100 * 1024

    def setUp(self):
        super().setUp()
        self._seed_tenant_session()

    @staticmethod
    def _sliced(rows):
        def fake(_settings, _tenant, limit=None, offset=0):
            return rows if limit is None else rows[offset:offset + limit]
        return fake

    def _html(self, path, target, rows):
        with patch("saas.tenant_membership.membership_for", return_value={"role": "owner"}), \
                patch(f"{ROUTES}.tenants_service.get_profile",
                      return_value=_profile("Parts Co", "Africa/Nairobi")), \
                patch(target, side_effect=self._sliced(rows)):
            response = self.client.get(path, headers={"Accept-Encoding": "identity"})
        self.assertEqual(response.status_code, 200)
        return response.get_data()

    def test_catalogue_of_3000_products_renders_under_budget(self):
        products = [{"id": str(uuid.UUID(int=i + 1)), "name": f"Fake product {i}",
                     "description": "Fake description " * 4, "category": "Cakes",
                     "sort_order": i, "attributes": {}, "is_active": True,
                     "variants": [{"id": str(uuid.UUID(int=10**6 + i)), "name": "1 kg",
                                   "code": f"V{i}", "price": 1000, "is_active": True,
                                   "attributes": {}, "availability": "available"}]}
                    for i in range(3000)]
        html = self._html(f"/t/{TENANT_A}/catalogue",
                          f"{ROUTES}.catalogue_service.list_catalogue", products)
        self.assertLess(len(html), self.BUDGET)

    def test_quotations_of_5000_rows_render_under_budget(self):
        rows = [PaginationTests._quote(i) for i in range(5000)]
        html = self._html(f"/t/{TENANT_A}/quotations",
                          f"{ROUTES}.quotations_service.list_quotations", rows)
        self.assertLess(len(html), self.BUDGET)


# ---------------------------------------------------------------------------
# Revision 4: stored message marks (migration 0065) with a safe fallback
# ---------------------------------------------------------------------------

class _ProbeCursor:
    """Answers the marks probe and records every statement."""

    def __init__(self, probe_row):
        self.probe_row = probe_row
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append(sql)

    def fetchone(self):
        return self.probe_row


class MessageMarksProbeTests(unittest.TestCase):
    def setUp(self):
        from platform_admin.services import customers  # noqa: PLC0415
        self.customers = customers
        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)

    def test_probe_result_decides_and_is_cached(self):
        for row, expected in (((True,), True), ((False,), False), ((None,), False), (None, False)):
            with self.subTest(row=row):
                self.customers.reset_marks_probe()
                cursor = _ProbeCursor(row)
                self.assertIs(self.customers._marks_available(cursor), expected)
                self.assertIs(self.customers._marks_available(cursor), expected)
                self.assertEqual(len(cursor.statements), 1)  # second answer came from the cache

    def test_probe_is_repeated_after_the_recheck_interval(self):
        cursor = _ProbeCursor((False,))
        self.assertFalse(self.customers._marks_available(cursor))
        with patch("platform_admin.services.customers._MARKS_RECHECK_SECONDS", -1):
            cursor.probe_row = (True,)
            self.assertTrue(self.customers._marks_available(cursor))
        self.assertEqual(len(cursor.statements), 2)

    def test_environment_switch_forces_the_old_queries_without_a_probe(self):
        cursor = _ProbeCursor((True,))
        for value in ("0", "false", "OFF"):
            with self.subTest(value=value), patch.dict("os.environ", {"INBOX_MESSAGE_MARKS": value}):
                self.assertFalse(self.customers._marks_available(cursor))
        self.assertEqual(cursor.statements, [])

    def test_probe_is_read_only_and_checks_privilege(self):
        sql = self.customers._MARKS_PROBE_SQL.lower()
        self.assertIn("to_regclass('public.conversation_message_marks')", sql)
        self.assertIn("has_table_privilege", sql)
        for word in ("insert ", "update ", "delete ", "create ", "alter "):
            self.assertNotIn(word, sql)


class MessageMarksSqlTests(unittest.TestCase):
    """Shape of the statements with and without migration 0065 (no database needed)."""

    WHERE = "where c.tenant_id = app.current_tenant_id()"

    def setUp(self):
        from platform_admin.services import customers  # noqa: PLC0415
        self.customers = customers
        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)

    def test_stored_predicate_is_tenant_scoped_and_matches_the_definition(self):
        sql = self.customers._UNREAD_MARKS_SQL.format(conv="c")
        self.assertIn("uk.tenant_id = app.current_tenant_id()", sql)
        self.assertIn("uk.conversation_id = c.id", sql)
        self.assertIn("uk.last_inbound_at > coalesce(uk.last_outbound_at, '-infinity'::timestamptz)", sql)
        self.assertNotIn("public.messages", sql)

    def test_counts_sql_reads_messages_only_without_the_marks(self):
        with_marks = self.customers._inbox_counts_sql("", use_marks=True)
        without = self.customers._inbox_counts_sql("", use_marks=False)
        self.assertNotIn("public.messages", with_marks)
        self.assertIn("k.tenant_id = app.current_tenant_id()", with_marks)
        self.assertIn("public.messages", without)
        self.assertNotIn("conversation_message_marks", without)
        for sql in (with_marks, without):
            self.assertIn("where c.tenant_id = app.current_tenant_id()", sql)

    def test_page_first_sql_limits_before_reading_messages(self):
        sql = self.customers._inbox_page_sql(self.WHERE, paged_first=True)
        page, rest = sql.split(")\n            select", 1)
        self.assertIn("limit %s offset %s", page)
        self.assertNotIn("public.messages", page)        # the page is chosen from stored columns
        self.assertIn("public.messages", rest)           # previews only for the chosen rows
        self.assertNotIn("limit %s offset %s", rest)
        self.assertEqual(sql.count("%s"), 2)
        self.assertIn("k.tenant_id = app.current_tenant_id()", page)
        self.assertIn("c.tenant_id = app.current_tenant_id()", rest)
        legacy = self.customers._inbox_page_sql(self.WHERE, paged_first=False)
        self.assertNotIn("conversation_message_marks", legacy)
        self.assertEqual(legacy.count("%s"), 2)

    def _run_inbox(self, probe_row, **kwargs):
        from contextlib import contextmanager  # noqa: PLC0415

        cursor = _ProbeCursor(probe_row)
        cursor.description = []
        cursor.fetchall = lambda: []
        real_fetchone = cursor.fetchone
        answers = iter([real_fetchone(), (0,)])  # probe, then the row count
        cursor.fetchone = lambda: next(answers)

        @contextmanager
        def fake_transaction(_tenant, _url):
            yield cursor

        settings = type("S", (), {"app_database_url": "postgresql://unused"})()
        with patch("platform_admin.services.customers.tenant_transaction", fake_transaction):
            self.customers.inbox_threads(settings, TENANT_A, **kwargs)
        return cursor.statements

    def test_inbox_uses_page_first_only_with_marks_and_no_search(self):
        _probe, _count, page = self._run_inbox((True,))
        self.assertIn("with page as", page)
        self.customers.reset_marks_probe()
        _probe, _count, page = self._run_inbox((True,), search="cake")
        self.assertNotIn("with page as", page)  # searching the preview text needs every chat
        self.customers.reset_marks_probe()
        _probe, _count, page = self._run_inbox((False,))
        self.assertNotIn("conversation_message_marks", page)

    def test_unread_filter_switches_predicate_with_the_marks(self):
        _probe, count, page = self._run_inbox((True,), view="unread")
        self.assertIn("conversation_message_marks uk", count)
        self.assertIn("conversation_message_marks uk", page)
        self.customers.reset_marks_probe()
        _probe, count, _page = self._run_inbox((False,), view="unread")
        self.assertNotIn("conversation_message_marks", count)
        self.assertIn("order by um.received_at desc", count)


class Migration0065TextTests(unittest.TestCase):
    """Static guarantees of the migration file (the role-model path test runs it for real)."""

    TEXT = (ROOT / "db" / "migrations" / "0065_conversation_message_marks.sql").read_text(encoding="utf-8")
    SQL = "\n".join(line for line in TEXT.splitlines() if not line.lstrip().startswith("--")).lower()

    def test_table_is_rls_forced_backend_only_and_has_no_delete_grant(self):
        self.assertIn("alter table public.conversation_message_marks enable row level security", self.SQL)
        self.assertIn("alter table public.conversation_message_marks force row level security", self.SQL)
        self.assertIn("using (tenant_id = app.current_tenant_id())", self.SQL)
        self.assertIn("with check (tenant_id = app.current_tenant_id())", self.SQL)
        self.assertIn("revoke all on public.conversation_message_marks from public, anon, authenticated", self.SQL)
        self.assertIn("grant select, insert, update on public.conversation_message_marks to app_backend", self.SQL)
        self.assertNotIn("grant delete", self.SQL)
        self.assertNotIn("grant all", self.SQL)

    def test_no_definer_function_and_search_path_is_pinned(self):
        self.assertNotIn("security definer", self.SQL)
        self.assertEqual(self.SQL.count("set search_path = pg_catalog, pg_temp"), 1)
        self.assertEqual(self.SQL.count("create or replace function"), 1)
        self.assertEqual(self.SQL.count("revoke execute on function"), 1)

    def test_row_triggers_are_deferred_and_nothing_existing_is_altered_or_dropped(self):
        self.assertEqual(self.SQL.count("deferrable initially deferred"), 3)
        self.assertEqual(self.SQL.count("create constraint trigger"), 3)
        self.assertNotIn("drop table", self.SQL)
        self.assertNotIn("drop column", self.SQL)
        self.assertNotIn("drop policy", self.SQL)
        self.assertNotIn("drop index", self.SQL)
        self.assertNotIn("alter table public.messages", self.SQL)
        self.assertNotIn("alter table public.conversations", self.SQL)
        self.assertNotIn("update public.", self.SQL)
        self.assertNotIn("delete from", self.SQL)
        self.assertNotIn("truncate", self.SQL)

    def test_inventories_list_the_new_table(self):
        try:
            import saas_test_support as support  # noqa: PLC0415
        except ImportError:
            from tests import saas_test_support as support  # type: ignore[no-redef]  # noqa: PLC0415
        self.assertIn(("conversation_message_marks", "tenant_id"), support.TENANT_SCOPED_TABLES)
        self.assertIn("conversation_message_marks", support.AUTHENTICATED_INACCESSIBLE_TABLES)


class MessageMarksDatabaseTests(SaasDatabaseTestCase):
    """Migration 0065 on the real schema with RLS (CI; skipped without a test database)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from platform_admin.config import Settings  # noqa: PLC0415
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False,
                                app_database_url=app_backend_test_url())
        with as_superuser() as cursor:
            cursor.execute("select to_regclass('public.conversation_message_marks') is not null")
            if not cursor.fetchone()[0]:
                raise unittest.SkipTest("migration 0065 is not applied to the test database")

    def setUp(self):
        from platform_admin.services import customers  # noqa: PLC0415
        self.customers = customers
        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)

    @staticmethod
    def _write(sql, params=()):
        """A COMMITTED change as the migration role (``as_superuser`` always rolls back, and the
        marks are maintained when the writing transaction commits)."""
        import psycopg  # noqa: PLC0415

        with psycopg.connect(require_test_database_url()) as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)

    def _conversation(self, tenant_id=TENANT_ONE_ID):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(tenant_id, self.settings.app_database_url) as cursor:
            cursor.execute("select id from public.tenant_channels "
                           "where tenant_id = app.current_tenant_id() limit 1")
            channel_id = str(cursor.fetchone()[0])
        customer = self.customers.get_or_create_customer(
            self.settings, tenant_id, channel_id, f"+254711{uuid.uuid4().int % 10**6:06d}")
        conversation = self.customers.get_or_create_conversation(
            self.settings, tenant_id, customer["id"], channel_id)

        self.addCleanup(
            self._write, "delete from public.customers where id = %s", (str(customer["id"]),))
        return channel_id, str(conversation["id"])

    def _message(self, tenant_id, channel_id, conversation_id, direction, minute):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(tenant_id, self.settings.app_database_url) as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, message_type, body_text, received_at) values (app.current_tenant_id(), "
                "%s, %s, %s, %s, 'text', 'x', timestamptz '2026-01-01' + %s * interval '1 minute')",
                (channel_id, conversation_id, direction,
                 "customer" if direction == "inbound" else "staff", minute))

    def _mark(self, conversation_id):
        with as_superuser() as cursor:
            cursor.execute(
                "select extract(epoch from last_inbound_at - timestamptz '2026-01-01') / 60, "
                "extract(epoch from last_outbound_at - timestamptz '2026-01-01') / 60 "
                "from public.conversation_message_marks where conversation_id = %s",
                (conversation_id,))
            row = cursor.fetchone()
        return None if row is None else tuple(None if v is None else int(v) for v in row)

    def _both(self, call):
        """Run a service read with the marks and with the pre-0065 queries."""
        self.customers.reset_marks_probe()
        with_marks = call()
        self.customers.reset_marks_probe()
        with patch.dict("os.environ", {"INBOX_MESSAGE_MARKS": "0"}):
            without = call()
        self.customers.reset_marks_probe()
        return with_marks, without

    def test_marks_follow_messages_written_by_the_application_role(self):
        channel, conversation = self._conversation()
        self.assertIsNone(self._mark(conversation))
        self._message(TENANT_ONE_ID, channel, conversation, "inbound", 5)
        self.assertEqual(self._mark(conversation), (5, None))
        self._message(TENANT_ONE_ID, channel, conversation, "outbound", 9)
        self._message(TENANT_ONE_ID, channel, conversation, "inbound", 2)   # older: no change
        self.assertEqual(self._mark(conversation), (5, 9))

    def test_marks_are_isolated_per_tenant_and_not_deletable_by_the_backend(self):
        channel, conversation = self._conversation()
        self._message(TENANT_ONE_ID, channel, conversation, "inbound", 1)
        with self.backend(TENANT_TWO_ID) as cursor:
            cursor.execute("select count(*) from public.conversation_message_marks "
                           "where conversation_id = %s", (conversation,))
            self.assertEqual(cursor.fetchone()[0], 0)
        with self.backend(None) as cursor:
            cursor.execute("select count(*) from public.conversation_message_marks")
            self.assertEqual(cursor.fetchone()[0], 0)
        with self.backend(TENANT_ONE_ID) as cursor:
            cursor.execute("select has_table_privilege('public.conversation_message_marks', 'delete'), "
                           "has_table_privilege('public.conversation_message_marks', 'truncate')")
            self.assertEqual(cursor.fetchone(), (False, False))

    def test_recompute_on_update_delete_and_conversation_removal(self):
        channel, first = self._conversation()
        _, second = self._conversation()
        self._message(TENANT_ONE_ID, channel, first, "inbound", 3)
        self._message(TENANT_ONE_ID, channel, first, "outbound", 4)
        self._write("update public.messages set conversation_id = %s "
                    "where conversation_id = %s and direction = 'inbound'", (second, first))
        self.assertEqual(self._mark(first), (None, 4))
        self.assertEqual(self._mark(second), (3, None))
        self._write("delete from public.messages where conversation_id = %s", (second,))
        self.assertEqual(self._mark(second), (None, None))
        self._write("delete from public.conversations where id = %s", (first,))
        self.assertIsNone(self._mark(first))

    def test_inbox_results_are_identical_with_and_without_the_marks(self):
        channel, waiting = self._conversation()
        _, answered = self._conversation()
        _, tied = self._conversation()
        _, empty = self._conversation()
        for minute in (1, 2, 3):
            self._message(TENANT_ONE_ID, channel, waiting, "inbound", minute)
        self._message(TENANT_ONE_ID, channel, answered, "inbound", 1)
        self._message(TENANT_ONE_ID, channel, answered, "outbound", 2)
        self._message(TENANT_ONE_ID, channel, tied, "inbound", 7)
        self._message(TENANT_ONE_ID, channel, tied, "outbound", 7)   # a tie is not "waiting"

        def listing(**kwargs):
            rows, total = self.customers.inbox_threads(
                self.settings, TENANT_ONE_ID, page_size=100, **kwargs)
            return [(str(r["id"]), r["unread_count"], r["preview_at"]) for r in rows], total

        for kwargs in ({}, {"view": "unread"}, {"exclude_archived": True}, {"status": "open"}):
            with self.subTest(kwargs=kwargs):
                with_marks, without = self._both(lambda kwargs=kwargs: listing(**kwargs))
                self.assertEqual(with_marks, without)
        unread_ids = {row[0] for row in self._both(lambda: listing(view="unread"))[0][0]}
        self.assertIn(waiting, unread_ids)
        self.assertFalse({answered, tied, empty} & unread_ids)
        counts_marks, counts_plain = self._both(
            lambda: self.customers.inbox_counts(self.settings, TENANT_ONE_ID))
        self.assertEqual(counts_marks, counts_plain)


class LoadTestScriptGuardTests(unittest.TestCase):
    """The staging load test refuses production-looking and unconfirmed hosts, and is GET-only."""

    def setUp(self):
        import importlib.util  # noqa: PLC0415

        path = ROOT / "scripts" / "perf_audit" / "load_test.py"
        spec = importlib.util.spec_from_file_location("t1026_load_test", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.source = path.read_text(encoding="utf-8")

    def test_target_guard(self):
        check = self.module.check_target
        self.assertEqual(check("http://127.0.0.1:5000", None), "127.0.0.1")
        self.assertEqual(check("https://staging.example.test", "staging.example.test"),
                         "staging.example.test")
        for url, confirm in (("https://staging.example.test", None),
                             ("https://staging.example.test", "other.example.test"),
                             ("https://saas-project-production-cbf1.up.railway.app",
                              "saas-project-production-cbf1.up.railway.app"),
                             ("not a url", None)):
            with self.subTest(url=url, confirm=confirm), self.assertRaises(SystemExit):
                check(url, confirm)

    def test_it_only_reads_and_needs_a_cookie(self):
        self.assertNotIn("method=", self.source)      # urllib default: GET
        self.assertNotIn("data=", self.source)
        with patch.dict("os.environ", {"LOADTEST_COOKIE": ""}), self.assertRaises(SystemExit):
            self.module.main(["--base-url", "http://127.0.0.1:1", "--tenant", "x"])

    def test_percentiles(self):
        values = [float(v) for v in range(1, 101)]
        self.assertEqual(self.module.percentile(values, 50), 50.0)
        self.assertEqual(self.module.percentile(values, 95), 95.0)
        self.assertEqual(self.module.percentile([], 95), 0.0)
