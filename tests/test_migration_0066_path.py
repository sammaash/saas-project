"""Migration 0066 (plan tiers) on the production (Supabase) role model, through the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0065 + local + seed by the real runner; every case works on a fresh copy and applies 0066.

  C01 clean apply as the non-superuser: usage table with forced RLS, ``app_backend`` holds exactly
      SELECT + INSERT on it (no UPDATE/DELETE/TRUNCATE), nothing for anon/authenticated/service_role/
      PUBLIC, the three plan rows hold valid versioned limits, the ledger records the checksum
  C02 re-application is a runner no-op
  C03 the backfill puts every tenant WITHOUT a live subscription on an active Growth subscription
      marked founding (30% off, 12 months), and leaves tenants that already have one untouched
  C04 additive: no existing table loses a column/policy/grant; only the three new subscriptions
      columns and the plan rows differ
  C05 a failure injected after the table is created rolls everything back
  C06 the usage table counts once per (tenant, metric, event_key) and is tenant-scoped

Runs on PostgreSQL 16, 17 and 18 (a missing server binary skips locally and fails when
SAAS_REQUIRE_PG<major>_REGRESSION=1, as in CI).
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from db import run_migrations as runner  # noqa: E402  (the real migration runner)
from saas import plans  # noqa: E402
from pg_role_emulation import BOOTSTRAP, OPERATOR, SupabaseRoleCluster  # noqa: E402

MIGRATIONS_DIR = REPO / "db" / "migrations"
NAME = "0066_plan_tiers.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m66_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0066 FAILURE'; end $inj$;"
NEW_TABLES = ("tenant_usage_events",)


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0066PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0066-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0066-dirs-"))
        cls.addClassCleanup(shutil.rmtree, cls.workdir, ignore_errors=True)
        cls._n = 0
        with cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {TEMPLATE} owner {OPERATOR}")
        with cls.cluster.connect(OPERATOR, TEMPLATE) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                runner.apply_migrations(c, cls._dir(None, include=False))
                c.execute("select set_config('saas.allow_dev_data', 'on', false)")
                runner.apply_all(c, REPO / "db" / "local", "local")
                runner.apply_all(c, REPO / "db" / "seeds", "seed")
            finally:
                if granted:
                    runner.release_provisioner_access(c)

    # ------------------------------------------------------------------ helpers
    @classmethod
    def _dir(cls, text: str | None, include: bool = True) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < NAME:
                shutil.copyfile(p, d / p.name)
        if include:
            (d / NAME).write_text(text if text is not None else TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m66_c{type(self)._n:02d}"
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")
            c.execute(f"create database {db} template {TEMPLATE} owner {OPERATOR}")
        self.addCleanup(self._drop_db, db)
        return db

    def _drop_db(self, db: str) -> None:
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")

    def _install(self, db: str, text: str | None = None, user: str = OPERATOR):
        import psycopg  # noqa: PLC0415

        d = self._dir(text)
        with self.cluster.connect(user, db) as c:
            granted = runner.ensure_provisioner_access(c) if user == OPERATOR else False
            try:
                return None, None, runner.apply_migrations(c, d)
            except psycopg.Error as e:
                c.rollback()
                return (e.diag.message_primary or str(e)), e.sqlstate, []
            finally:
                if granted:
                    runner.release_provisioner_access(c)

    def _q(self, db: str, sql: str, params=()):
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            return [tuple(r) for r in c.execute(sql, params or None).fetchall()]

    def _snapshot(self, db: str, tables=None) -> dict:
        skip = list(NEW_TABLES)
        return {
            "policies": self._q(db, "select tablename, policyname, cmd, roles::text, qual, with_check from "
                                    "pg_policies where tablename <> all(%s) order by 1, 2", (skip,)),
            "columns": self._q(db, "select table_name, column_name, data_type from information_schema.columns "
                                   "where table_schema = 'public' and table_name <> all(%s) order by 1, 2",
                               (skip,)),
            "grants": self._q(db, "select table_name, grantee, privilege_type from "
                                  "information_schema.role_table_grants where table_schema = 'public' and "
                                  "table_name <> all(%s) order by 1, 2, 3", (skip,)),
        }

    def _present(self, db: str) -> dict:
        return {
            "table": self._q(db, "select to_regclass('public.tenant_usage_events')::text"),
            "columns": self._q(db, "select column_name from information_schema.columns where table_name = "
                                   "'subscriptions' and column_name like 'founding%' order by 1"),
            "plans": self._q(db, "select code, monthly_price::text, limits::text from public.plans order by 1"),
            "ledger": self._q(db, "select version from public.saas_schema_migrations order by 1"),
        }

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class where relname = "
                                     "'tenant_usage_events' and relnamespace = 'public'::regnamespace"),
                         [(True, True)])
        self.assertEqual(self._q(db, "select string_agg(privilege_type, ',' order by privilege_type) from "
                                     "information_schema.role_table_grants where table_name = "
                                     "'tenant_usage_events' and grantee = 'app_backend'"), [("INSERT,SELECT",)])
        self.assertEqual(self._q(db, "select count(*) from pg_class where relkind = 'S' and relname like "
                                     "'tenant_usage_events%%'"), [(0,)])     # no sequence for the exposed roles
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name = 'tenant_usage_events' and grantee in ('anon', "
                                     "'authenticated', 'service_role', 'PUBLIC')"), [(0,)])
        rows = {r[0]: r for r in self._q(db, "select code, monthly_price::int, limits::text from public.plans "
                                             "where code in ('starter', 'growth', 'business')")}
        self.assertEqual({c: rows[c][1] for c in rows}, {"starter": 2900, "growth": 7500, "business": 18000})
        for code, (_, _, limits) in rows.items():
            # 0066 predates the lead_qualification feature (added to the plan rows by 0068).
            expected = plans.stored_limits(code, before_0072=True)
            expected["features"] = [f for f in expected["features"] if f != plans.LEAD_QUALIFICATION]
            self.assertEqual(plans.validate_limits(json.loads(limits)), plans.validate_limits(expected))
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        before = self._present(db)
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._present(db), before)

    def test_c03_backfill_puts_unsubscribed_tenants_on_founding_growth(self):
        db = self._fresh_db()
        a, b_, c = (str(uuid.uuid4()) for _ in range(3))
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as conn:
            conn.execute("insert into public.tenants (id, name, slug, status) values "
                         "(%s, 'Backfill A', %s, 'active'), (%s, 'Backfill B', %s, 'active')",
                         (a, f"bf-a-{a[:8]}", b_, f"bf-b-{b_[:8]}"))
            # B already has a (cancelled) subscription only: it still counts as having none live.
            conn.execute("insert into public.subscriptions (tenant_id, plan_id, status) values "
                         "(%s, (select id from public.plans where code = 'starter'), 'cancelled')", (b_,))
        seeded = self._q(db, "select tenant_id::text, plan_id::text, status from public.subscriptions "
                             "where tenant_id <> all(%s) order by 1", ([a, b_],))
        self.assertTrue(seeded, "the seed gives the two fixture tenants a subscription")
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        for tenant in (a, b_):
            row = self._q(db, "select p.code, s.status, s.billing_method, s.founding, s.founding_discount_percent, "
                              "(s.founding_until - current_date) from public.subscriptions s join public.plans p "
                              "on p.id = s.plan_id where s.tenant_id = %s and s.status = 'active'", (tenant,))
            self.assertEqual(len(row), 1, tenant)
            code, status, method, founding, percent, days = row[0]
            self.assertEqual((code, status, method, founding, percent), ("growth", "active", "manual", True, 30))
            self.assertTrue(360 <= days <= 367, days)
        self.assertEqual(self._q(db, "select tenant_id::text, plan_id::text, status from public.subscriptions "
                                     "where tenant_id <> all(%s) order by 1", ([a, b_],)), seeded)
        self.assertEqual(self._q(db, "select count(*) from public.subscriptions where founding"), [(2,)])

    def test_c04_nothing_existing_is_removed_or_changed(self):
        db = self._fresh_db()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        after = self._snapshot(db)
        self.assertEqual(after["policies"], before["policies"])
        self.assertEqual(after["grants"], before["grants"])
        added = [c for c in after["columns"] if c not in before["columns"]]
        self.assertEqual(sorted(added), [("subscriptions", "founding", "boolean"),
                                         ("subscriptions", "founding_discount_percent", "smallint"),
                                         ("subscriptions", "founding_until", "date")])
        self.assertEqual([c for c in before["columns"] if c not in after["columns"]], [])

    def test_c05_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before = self._present(db)
        err, _, ran = self._install(db, _inject("grant select, insert on public.tenant_usage_events to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._present(db), before)
        self.assertEqual(before["table"], [(None,)])
        self.assertEqual(before["columns"], [])

    def test_c06_the_usage_table_counts_once_per_key_and_is_tenant_scoped(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        t1, t2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
        import psycopg  # noqa: PLC0415

        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (t1,))
            sql = ("insert into public.tenant_usage_events (tenant_id, metric, period, event_key) "
                   "values (app.current_tenant_id(), 'ai_replies', '2027-01', 'k1') "
                   "on conflict (tenant_id, metric, event_key) do nothing")
            self.assertEqual(conn.execute(sql).rowcount, 1)
            self.assertEqual(conn.execute(sql).rowcount, 0)           # the retry counts nothing
            self.assertEqual(conn.execute("select count(*) from public.tenant_usage_events").fetchone()[0], 1)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("update public.tenant_usage_events set qty = 9")
            conn.rollback()
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("insert into public.tenant_usage_events (tenant_id, metric, period, event_key) "
                         "values (%s, 'ai_replies', '2027-01', 'k1')", (t1,))
            conn.commit()
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (t2,))
            self.assertEqual(conn.execute("select count(*) from public.tenant_usage_events").fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):   # RLS: another tenant's row
                conn.execute("insert into public.tenant_usage_events (tenant_id, metric, period, event_key) "
                             "values (%s, 'bookings', '2027-01', 'x')", (t1,))
            conn.rollback()


class Migration0066PathPg16Tests(_Migration0066PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0066PathPg17Tests(_Migration0066PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0066PathPg18Tests(_Migration0066PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
