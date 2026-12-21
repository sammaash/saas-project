"""Migration 0076 (out-of-stock flow, T1060) on the production (Supabase) role model, through the REAL runner.

  C01 clean apply: the three tenant tables have forced RLS and app_backend holds exactly the grants
      the application needs (nothing for anon / authenticated / service_role / PUBLIC, no DELETE); the
      rollout row exists; the due-tenants function is owned by the provisioner and executable by
      app_backend only; the ledger has the checksum
  C02 re-application is a runner no-op
  C03 additive: no existing policy, grant or column changes
  C04 a failure injected after the tables are created rolls everything back
  C05 tenant-scoped: another tenant's rows are invisible, one ask per product + customer + day, one
      alert per product + day, one summary per tenant + day, and a product of another tenant cannot be
      referenced (composite FK)
  C06 without 0057 the migration fails closed
  C07 app.stockout_due_tenants() lists a tenant with a recent ask until its summary is settled

Runs on PostgreSQL 16, 17 and 18 (a missing server binary skips locally and fails when
SAAS_REQUIRE_PG<major>_REGRESSION=1, as in CI).
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from db import run_migrations as runner  # noqa: E402  (the real migration runner)
from pg_role_emulation import BOOTSTRAP, OPERATOR, SupabaseRoleCluster  # noqa: E402

MIGRATIONS_DIR = REPO / "db" / "migrations"
NAME = "0076_out_of_stock_flow.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m76_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0076 FAILURE'; end $inj$;"
NEW_TABLES = ("stockout_rollout", "stockout_settings", "stockout_asks", "stockout_notices")
T1, T2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0076PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0076-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0076-dirs-"))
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
    def _dir(cls, text: str | None, include: bool = True, skip: str | None = None) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < NAME and p.name != skip:
                shutil.copyfile(p, d / p.name)
        if include:
            (d / NAME).write_text(text if text is not None else TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m76_c{type(self)._n:02d}"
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

    def _snapshot(self, db: str) -> dict:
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

    # ------------------------------------------------------------------ cases
    def _seed(self, db: str):
        """A product, customer and conversation per tenant (as the operator, RLS bypassed by owner)."""
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            out = {}
            for tenant in (T1, T2):
                product = c.execute("insert into public.products (tenant_id, name) values (%s, %s) returning id",
                                    (tenant, f"P-{tenant[:2]}")).fetchone()[0]
                customer = c.execute("insert into public.customers (tenant_id, name, wa_id) values (%s, %s, %s) "
                                     "returning id", (tenant, "Test", f"1555{tenant[:2]}00001")).fetchone()[0]
                out[tenant] = (str(product), str(customer))
            return out

    def _as_backend(self, db: str, tenant: str, sql: str, params=()):
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("set local role app_backend")
            c.execute("select set_config('app.tenant_id', %s, true)", (tenant,))
            try:
                cursor = c.execute(sql, params or None)
                rows = [tuple(r) for r in cursor.fetchall()] if cursor.description else []
                c.commit()
                return rows
            except Exception:
                c.rollback()
                raise

    def test_c01_clean_apply(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        for table in NEW_TABLES[1:]:
            self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class "
                                         "where oid = %s::regclass", (f"public.{table}",)), [(True, True)])
        grants = {(t, g, p) for t, g, p in self._q(
            db, "select table_name, grantee, privilege_type from information_schema.role_table_grants "
                "where table_schema = 'public' and table_name = any(%s)", (list(NEW_TABLES),))
            if g in ("app_backend", "anon", "authenticated", "service_role", "PUBLIC")}
        self.assertEqual(grants, {
            ("stockout_settings", "app_backend", "SELECT"), ("stockout_settings", "app_backend", "INSERT"),
            ("stockout_settings", "app_backend", "UPDATE"), ("stockout_asks", "app_backend", "SELECT"),
            ("stockout_asks", "app_backend", "INSERT"), ("stockout_notices", "app_backend", "SELECT"),
            ("stockout_notices", "app_backend", "INSERT"), ("stockout_notices", "app_backend", "UPDATE"),
            ("stockout_rollout", "app_backend", "SELECT")})
        self.assertEqual(self._q(db, "select count(*) from public.stockout_rollout"), [(1,)])
        self.assertEqual(self._q(db, "select pg_get_userbyid(proowner) from pg_proc where proname = 'stockout_due_tenants'"),
                         [("saas_platform_provisioner",)])
        self.assertEqual(self._q(db, "select has_function_privilege('app_backend', 'app.stockout_due_tenants()', 'execute'), "
                                     "has_function_privilege('authenticated', 'app.stockout_due_tenants()', 'execute'), "
                                     "has_function_privilege('anon', 'app.stockout_due_tenants()', 'execute')"),
                         [(True, False, False)])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))

    def test_c03_additive(self):
        db = self._fresh_db()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._snapshot(db), before)

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        err, _, ran = self._install(db, _inject("create index if not exists stockout_asks_recent_idx\n  on public.stockout_asks (created_at);"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        for table in NEW_TABLES:
            self.assertEqual(self._q(db, "select to_regclass(%s) is null", (f"public.{table}",)), [(True,)])

    def test_c05_tenant_scoped_and_once_only(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        ids = self._seed(db)
        p1, c1 = ids[T1]
        p2, _ = ids[T2]
        ask = ("insert into public.stockout_asks (tenant_id, product_id, customer_id, asked_on) "
               "values (app.current_tenant_id(), %s, %s, %s) returning id")
        self._as_backend(db, T1, ask, (p1, c1, "2026-12-02"))
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self._as_backend(db, T1, ask, (p1, c1, "2026-12-02"))            # one ask per day
        self._as_backend(db, T1, ask, (p1, c1, "2026-12-03"))
        self.assertEqual(self._as_backend(db, T2, "select count(*) from public.stockout_asks"), [(0,)])
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):          # a foreign product
            self._as_backend(db, T1, ask, (p2, c1, "2026-12-02"))
        alert = ("insert into public.stockout_notices (tenant_id, kind, product_id, notice_date) "
                 "values (app.current_tenant_id(), 'alert', %s, '2026-12-02') returning id")
        self._as_backend(db, T1, alert, (p1,))
        with self.assertRaises(psycopg.errors.UniqueViolation):              # one alert per product + day
            self._as_backend(db, T1, alert, (p1,))
        summary = ("insert into public.stockout_notices (tenant_id, kind, notice_date) "
                   "values (app.current_tenant_id(), 'summary', '2026-12-02') returning id")
        self._as_backend(db, T1, summary)
        with self.assertRaises(psycopg.errors.UniqueViolation):              # one summary per tenant + day
            self._as_backend(db, T1, summary)
        with self.assertRaises(psycopg.errors.CheckViolation):               # alert without a product
            self._as_backend(db, T1, "insert into public.stockout_notices (tenant_id, kind, notice_date) "
                                     "values (app.current_tenant_id(), 'alert', '2026-12-09') returning id")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):        # no DELETE grant
            self._as_backend(db, T1, "delete from public.stockout_asks returning id")

    def test_c06_without_0057_the_migration_fails_closed(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("drop table public.restock_subscriptions cascade")
        err, state, ran = self._install(db)
        self.assertIn("0076", err or "")
        self.assertEqual(ran, [])

    def test_c07_due_tenants_until_the_summary_is_settled(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        ids = self._seed(db)
        p1, c1 = ids[T1]
        self.assertEqual(self._q(db, "select count(*) from app.stockout_due_tenants()"), [(0,)])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.stockout_asks (tenant_id, product_id, customer_id, asked_on) "
                      "values (%s, %s, %s, current_date)", (T1, p1, c1))
        self.assertEqual(self._q(db, "select * from app.stockout_due_tenants()"), [(__import__("uuid").UUID(T1),)])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.stockout_notices (tenant_id, kind, notice_date, status) "
                      "values (%s, 'summary', current_date, 'sent')", (T1,))
        self.assertEqual(self._q(db, "select count(*) from app.stockout_due_tenants()"), [(0,)])


class Migration0076PathPg16Tests(_Migration0076PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0076PathPg17Tests(_Migration0076PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0076PathPg18Tests(_Migration0076PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
