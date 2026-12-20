"""Migration 0071 (extra AI replies, T1048) on the production (Supabase) role model, through the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0070 + local + seed by the real runner; every case works on a fresh copy and applies 0071.

  C01 clean apply: the extras table has forced RLS and app_backend holds exactly SELECT + INSERT (as the
      0066 usage table), nothing for anon/authenticated/service_role/PUBLIC, no sequence; ledger checksum
  C02 re-application is a runner no-op
  C03 additive: no existing policy, grant or column changes (the only difference is the new table)
  C04 a failure injected after the table is created rolls everything back
  C05 the table is tenant-scoped (another tenant's rows are invisible and cannot be written), amounts must
      be > 0, a reason is required, and app_backend cannot UPDATE or DELETE
  C06 the grants and policies match the 0066 usage table's (same privileges, same two policies)
  C07 without 0066 the migration fails closed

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
NAME = "0071_ai_extra_replies.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m71_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0071 FAILURE'; end $inj$;"
NEW_TABLES = ("tenant_usage_extras",)
T1, T2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0071PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0071-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0071-dirs-"))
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
        db = f"m71_c{type(self)._n:02d}"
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
    def test_c01_clean_apply(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class where relname = "
                                     "'tenant_usage_extras' and relnamespace = 'public'::regnamespace"),
                         [(True, True)])
        self.assertEqual(self._q(db, "select string_agg(privilege_type, ',' order by privilege_type) from "
                                     "information_schema.role_table_grants where table_name = "
                                     "'tenant_usage_extras' and grantee = 'app_backend'"), [("INSERT,SELECT",)])
        self.assertEqual(self._q(db, "select count(*) from pg_class where relkind = 'S' and relname like "
                                     "'tenant_usage_extras%%'"), [(0,)])
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name = 'tenant_usage_extras' and grantee in ('anon', "
                                     "'authenticated', 'service_role', 'PUBLIC')"), [(0,)])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        before = self._q(db, "select version from public.saas_schema_migrations order by 1")
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._q(db, "select version from public.saas_schema_migrations order by 1"), before)

    def test_c03_nothing_existing_is_removed_or_changed(self):
        db = self._fresh_db()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._snapshot(db), before)

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        err, _, ran = self._install(db, _inject("grant select, insert on public.tenant_usage_extras to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._q(db, "select to_regclass('public.tenant_usage_extras')::text"), [(None,)])

    def test_c05_tenant_scoped_positive_amount_reason_required_no_update_or_delete(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        import psycopg  # noqa: PLC0415

        insert = ("insert into public.tenant_usage_extras (tenant_id, metric, period, amount, reason) "
                  "values (app.current_tenant_id(), 'ai_replies', '2027-01', %s, %s)")
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("insert into public.tenants (id, name, slug, status) values "
                         "(%s, 'Extras A', 'extras-a', 'active'), (%s, 'Extras B', 'extras-b', 'active') "
                         "on conflict do nothing", (T1, T2))
            conn.commit()
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (T1,))
            self.assertEqual(conn.execute(insert, (500, "goodwill")).rowcount, 1)
            self.assertEqual(conn.execute(insert, (250, "second")).rowcount, 1)        # additive: both stay
            self.assertEqual(conn.execute("select sum(amount) from public.tenant_usage_extras").fetchone()[0], 750)
            for bad in ((0, "x"), (-3, "x"), (5, ""), (5, "   ")):
                with self.assertRaises(psycopg.errors.CheckViolation, msg=str(bad)):
                    conn.execute("savepoint s")
                    try:
                        conn.execute(insert, bad)
                    finally:
                        conn.execute("rollback to savepoint s")
            for sql in ("update public.tenant_usage_extras set amount = 9", "delete from public.tenant_usage_extras"):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=sql):
                    conn.execute("savepoint s")
                    try:
                        conn.execute(sql)
                    finally:
                        conn.execute("rollback to savepoint s")
            conn.rollback()
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("insert into public.tenant_usage_extras (tenant_id, metric, period, amount, reason) "
                         "values (%s, 'ai_replies', '2027-01', 5, 'seed')", (T1,))
            conn.commit()
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (T2,))
            self.assertEqual(conn.execute("select count(*) from public.tenant_usage_extras").fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):             # RLS: another tenant's row
                conn.execute("insert into public.tenant_usage_extras (tenant_id, metric, period, amount, reason) "
                             "values (%s, 'ai_replies', '2027-01', 5, 'x')", (T1,))
            conn.rollback()

    def test_c06_grants_and_policies_match_the_0066_usage_table(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        grants = lambda t: self._q(db, "select grantee, privilege_type from information_schema.role_table_grants "  # noqa: E731
                                       "where table_schema = 'public' and table_name = %s order by 1, 2", (t,))
        self.assertEqual(grants("tenant_usage_extras"), grants("tenant_usage_events"))
        pol = lambda t: self._q(db, "select cmd, roles::text, qual, with_check from pg_policies "  # noqa: E731
                                    "where tablename = %s order by cmd", (t,))
        self.assertEqual(pol("tenant_usage_extras"), pol("tenant_usage_events"))
        self.assertEqual(len(pol("tenant_usage_extras")), 2)

    def test_c07_without_0066_the_migration_fails_closed(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("drop table public.tenant_usage_events")
        err, state, ran = self._install(db)
        self.assertIn("0066", err or "")
        self.assertEqual(ran, [])
        self.assertEqual(self._q(db, "select to_regclass('public.tenant_usage_extras')::text"), [(None,)])


class Migration0071PathPg16Tests(_Migration0071PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0071PathPg17Tests(_Migration0071PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0071PathPg18Tests(_Migration0071PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
