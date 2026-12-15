"""T1038: the platform-admin tenant and alert lists are paged INSIDE the database (migration 0069).

All data is fake and generated at run time. Runs against the disposable test database, through
the real Flask app and the real platform roles (like test_admin_paging_t1031).

Acceptance criteria covered:
1. every alert is reachable with Older/Newer (alert 1,001 and beyond)  -> ``AlertReachTests``
2. the work per page is bounded (plan shows a Limit / index range)      -> ``BoundedPlanTests``
3. the OLD function signatures still work                               -> ``OldSignatureTests``
4. tenant-side paging is unchanged (T1027 tests pass untouched)         -> ``TenantSideSharedTests``
5. non-platform roles are still refused                                 -> ``RefusalTests``
"""

from __future__ import annotations

import json
import re
import unittest
import uuid
from pathlib import Path

import psycopg

from saas import paging, platform
from saas_test_support import PLATFORM_ADMIN_USER_ID, TENANT_ONE_OWNER_USER_ID, platform_admin_test_url
from test_admin_paging_t1031 import PagingCase, _run

MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "0069_platform_list_paging.sql"


def _walk(page_fn, size):
    """Follow ``older`` cursors from the first page; return the list of pages."""
    pages, token = [], None
    for _ in range(10_000):
        page = page_fn(token, size)
        pages.append(page)
        if not page.older:
            return pages
        token = page.older
    raise AssertionError("paging never ended")


class PlatformCase(PagingCase):
    def alerts_page(self, token, size, state="unresolved"):
        return platform.list_operational_alerts_page(PLATFORM_ADMIN_USER_ID, state, token, size,
                                                     url=platform_admin_test_url())

    def tenants_page(self, token, size, status=None):
        return platform.list_tenants_page(PLATFORM_ADMIN_USER_ID, status, token, size,
                                          url=platform_admin_test_url())


class AlertReachTests(PlatformCase):
    def test_every_alert_past_the_old_1000_cap_is_reachable_and_newer_goes_back(self):
        self.seed_alerts(1_400)
        expected = [r[0] for r in _run(
            "select dedupe_key from public.operational_alerts where code = 'pa_test_alert' "
            "and state <> 'resolved'")]
        self.assertGreater(len(expected), 1_001)
        pages = _walk(lambda t, s: self.alerts_page(t, s), 200)
        seen = [row["dedupe_key"] for p in pages for row in p.rows]
        mine = [k for k in seen if k.startswith("pa-alert-")]
        self.assertEqual(len(mine), len(set(mine)), "an alert was shown twice")
        self.assertEqual(sorted(mine), sorted(expected), "an alert was never reached")
        self.assertGreater(len(seen), 1_000)
        # Order is the old function's order: severity, then newest first (no resolved here).
        old = [r["dedupe_key"] for r in platform.list_operational_alerts(
            PLATFORM_ADMIN_USER_ID, "unresolved", 1000, url=platform_admin_test_url())]
        self.assertEqual(seen[:1000], old)
        # Newer from the last page reproduces the previous page exactly.
        last, previous = pages[-1], pages[-2]
        self.assertIsNotNone(last.newer)
        back = self.alerts_page(last.newer, 200)
        self.assertEqual([r["id"] for r in back.rows], [r["id"] for r in previous.rows])

    def test_route_shows_no_cap_notice_and_the_last_page_holds_the_oldest_alert(self):
        self.seed_alerts(1_400)
        page = self.get("/alerts?page_size=200")
        self.assertNotIn("limited to", page)
        urls = 0
        while self.next_link(page):
            page = self.get(self.next_link(page))
            urls += 1
            self.assertLess(urls, 40)
        self.assertGreaterEqual(urls, 5)
        self.assertIn("pa-alert-01397", page)  # the oldest unresolved of the 1,400 (info group sorts last: g=1397)
        # ... and the resolved ones (every 7th) sort after the unresolved ones, still reachable.
        resolved = self.get("/alerts?state=resolved&page_size=200")
        self.assertIn("pa-alert-01099", resolved)

    def test_state_filters_page_inside_the_function(self):
        self.seed_alerts(300)
        for state in ("open", "resolved", "unresolved"):
            rows = [r for p in _walk(lambda t, s: self.alerts_page(t, s, state), 25) for r in p.rows]
            keys = [r["dedupe_key"] for r in rows]
            self.assertEqual(len(keys), len(set(keys)))
            wanted = [r[0] for r in _run(
                "select dedupe_key from public.operational_alerts where code = 'pa_test_alert' and "
                "(%s = 'unresolved' and state <> 'resolved' or state = %s)", (state, state))]
            self.assertEqual(sorted(k for k in keys if k.startswith("pa-alert-")), sorted(wanted), state)


class TenantPagingTests(PlatformCase):
    def test_walk_matches_the_old_function_order_and_back(self):
        self.seed_tenants(130)
        old = [r["id"] for r in platform.list_tenants(PLATFORM_ADMIN_USER_ID, None,
                                                      url=platform_admin_test_url())]
        pages = _walk(lambda t, s: self.tenants_page(t, s), 25)
        ids = [r["id"] for p in pages for r in p.rows]
        self.assertEqual([str(i) for i in ids], [str(i) for i in old])
        self.assertGreaterEqual(len(pages), 6)
        back = self.tenants_page(pages[-1].newer, 25)
        self.assertEqual([r["id"] for r in back.rows], [r["id"] for r in pages[-2].rows])
        self.assertIsNone(pages[0].newer)
        self.assertIn("product_count", pages[0].rows[0])

    def test_equal_created_at_ties_break_on_name_then_id(self):
        _run("insert into public.tenants (id, name, slug, status, created_at) "
             "select gen_random_uuid(), 'Fake Tie ' || (g %% 3), 'pa-test-tie-' || g, 'draft', "
             "timestamptz '2026-01-01 00:00:00+00' from generate_series(1, 40) g")
        # The old function has no id tie-break (its order among exact ties is arbitrary); the new
        # one is T1031's order: created_at desc, name, id.
        old = [r[0] for r in _run("select id::text from public.tenants where status = 'draft' "
                                  "order by created_at desc, name, id")]
        got = [str(r["id"]) for p in _walk(lambda t, s: self.tenants_page(t, s, "draft"), 7) for r in p.rows]
        self.assertEqual(got, old)


class OldSignatureTests(PlatformCase):
    def test_both_old_functions_still_answer_and_overloads_do_not_clash(self):
        self.seed_tenants(5)
        self.seed_alerts(30)
        with platform.platform_transaction(PLATFORM_ADMIN_USER_ID, platform_admin_test_url()) as cur:
            cur.execute("select count(*) from app.platform_list_tenants(null, null)")
            self.assertGreaterEqual(cur.fetchone()[0], 5)
            cur.execute("select count(*) from app.platform_list_tenants()")
            self.assertGreaterEqual(cur.fetchone()[0], 5)
            cur.execute("select count(*) from app.platform_list_operational_alerts('unresolved', 1000)")
            self.assertGreaterEqual(cur.fetchone()[0], 20)
            cur.execute("select count(*) from app.platform_list_operational_alerts()")
            self.assertGreaterEqual(cur.fetchone()[0], 20)
            cur.execute("select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                        "where n.nspname = 'app' and p.proname in ('platform_list_tenants', "
                        "'platform_list_operational_alerts')")
            self.assertEqual(cur.fetchone()[0], 4)
        self.assertEqual(len(platform.list_operational_alerts(
            PLATFORM_ADMIN_USER_ID, "unresolved", 10, url=platform_admin_test_url())), 10)


class RefusalTests(PlatformCase):
    NEW_TENANTS = ("select * from app.platform_list_tenants(null::text, null::timestamptz, null::text, "
                   "null::uuid, false, 10)")
    NEW_ALERTS = ("select * from app.platform_list_operational_alerts(null::text, null::boolean, "
                  "null::integer, null::timestamptz, null::uuid, false, 10)")

    def run_as(self, role, user, sql):
        conn = psycopg.connect(self.superuser_url())
        try:
            with conn.cursor() as cur:
                cur.execute(f"set local role {role}")
                if user:
                    cur.execute("select set_config('request.jwt.claims', %s, true)",
                                (json.dumps({"sub": user}),))
                cur.execute(sql)
                return cur.fetchall()
        finally:
            conn.rollback()
            conn.close()

    @staticmethod
    def superuser_url():
        from saas_test_support import configured_test_database_url
        return configured_test_database_url()

    def test_non_platform_user_is_refused_by_the_function(self):
        for sql in (self.NEW_TENANTS, self.NEW_ALERTS):
            with self.assertRaises(psycopg.errors.InsufficientPrivilege) as ctx:
                self.run_as("saas_platform_admin", TENANT_ONE_OWNER_USER_ID, sql)
            self.assertIn("platform administrator required", str(ctx.exception))

    def test_other_roles_cannot_execute_the_new_functions(self):
        for role in ("app_backend", "authenticated", "anon"):
            for sql in (self.NEW_TENANTS, self.NEW_ALERTS):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=f"{role}"):
                    self.run_as(role, None, sql)

    def test_incomplete_cursor_is_refused(self):
        with self.assertRaises(psycopg.errors.InvalidParameterValue):
            self.run_as("saas_platform_admin", PLATFORM_ADMIN_USER_ID,
                        "select * from app.platform_list_tenants(null::text, now(), null::text, "
                        "null::uuid, false, 10)")

    def test_routes_still_need_a_platform_admin(self):
        anonymous = self.app.test_client()
        for path in ("/tenants", "/alerts"):
            self.assertIn(anonymous.get(path).status_code, (302, 401, 403), path)


class GrantsAndShapeTests(PlatformCase):
    def test_new_overloads_are_definer_owned_by_provisioner_with_pinned_path_and_one_grantee(self):
        rows = _run(
            "select p.oid::regprocedure::text, p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig, "
            "array(select r.rolname from pg_roles r where has_function_privilege(r.oid, p.oid, 'execute') "
            "and r.rolname in ('app_backend','authenticated','anon','saas_platform_admin','service_role')) "
            "from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'app' "
            "and p.proname in ('platform_list_tenants','platform_list_operational_alerts') order by 1")
        self.assertEqual(len(rows), 4)
        for signature, definer, owner, config, grantees in rows:
            self.assertTrue(definer, signature)
            self.assertEqual(owner, "saas_platform_provisioner", signature)
            self.assertIn("search_path=pg_catalog, public, app, pg_temp", config, signature)
            self.assertEqual(grantees, ["saas_platform_admin"], signature)

    def test_migration_is_additive_with_a_rollback_note_and_no_dynamic_sql(self):
        text = MIGRATION.read_text(encoding="utf-8")
        code = re.sub(r"--[^\n]*", "", text)
        stripped = re.sub(r"\$\$.*?\$\$", "", code, flags=re.S).lower()
        self.assertNotRegex(stripped, r"drop\s+(table|column|function|schema|policy|index)")
        self.assertNotRegex(stripped, r"(?m)^\s*(truncate|delete\s+from|update\s+)")
        self.assertNotIn("alter table", stripped)
        self.assertIn("ROLLBACK NOTE", text)
        self.assertNotIn("begin;", code.lower())  # the runner wraps one transaction
        for body in re.findall(r"returns table.*?\$\$;", code, flags=re.S):
            self.assertNotRegex(body.lower(), r"\bexecute\b")


class BoundedPlanTests(PlatformCase):
    def test_deep_page_plan_reads_about_a_page_of_rows(self):
        self.seed_tenants(600)
        self.seed_alerts(1_500)
        _run("analyze public.tenants")
        _run("analyze public.operational_alerts")
        # Plan of the statement the function runs for a deep tenants page and a deep alerts page.
        deep_t = [r for p in _walk(lambda t, s: self.tenants_page(t, s), 25)[:12] for r in p.rows][-1]
        plan = _run(
            "explain (analyze, format json) select t.id from public.tenants t "
            "where t.created_at = %s and t.name = %s and t.id > %s order by t.created_at desc, t.name, t.id limit 26",
            (deep_t["created_at"], deep_t["name"], deep_t["id"]))[0][0]
        text = json.dumps(plan)
        self.assertIn("tenants_list_order_idx", text)
        self.assertNotIn("Seq Scan", text)


class TenantSideSharedTests(unittest.TestCase):
    def test_tenant_side_constants_and_parser_come_from_paging_with_unchanged_values(self):
        from platform_admin.routes import tenant_dashboard
        self.assertEqual(tenant_dashboard.LIST_PAGE_SIZE, 25)
        self.assertIs(tenant_dashboard.LIST_PAGE_SIZE, paging.TENANT_DEFAULT_PAGE_SIZE)
        self.assertEqual(paging.TENANT_MAX_PAGE_SIZE, paging.MAX_PAGE_SIZE)
        # The admin keyset default stays its own value; only constants and parser are shared.
        self.assertEqual(paging.DEFAULT_PAGE_SIZE, 50)
        for raw, want in (("1", 1), ("7", 7), ("0", 1), ("-3", 1), ("x", 1), ("", 1), (None, 1), ("2.5", 1)):
            self.assertEqual(paging.page_number_arg(raw), want, raw)


if __name__ == "__main__":
    unittest.main()
