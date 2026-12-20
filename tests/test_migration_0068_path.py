"""Migration 0068 (lead profiles, T1036) on the production (Supabase) role model, through the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0066 + local + seed by the real runner; every case works on a fresh copy and applies 0068.

  C01 clean apply: forced RLS, ``app_backend`` holds exactly SELECT + INSERT + UPDATE (no DELETE/TRUNCATE),
      nothing for anon/authenticated/service_role/PUBLIC, the plan rows hold valid limits with the new
      feature on Growth and Business only, the usage kind is accepted, the ledger has the checksum
  C02 re-application is a runner no-op
  C03 additive: no existing policy or grant changes; the only new objects are the table and its index,
      and the only changed constraint is the widened usage metric check
  C04 a failure injected after the table is created rolls everything back
  C05 the table is tenant-scoped (another tenant's row is invisible and cannot be written) and a
      profile cannot be created for a customer of another tenant (composite FK)
  C06 the plan update touches only the features array (a tuned limit is kept) and is idempotent
  C07 without 0066 the migration fails closed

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
NAME = "0068_lead_profiles.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m68_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0068 FAILURE'; end $inj$;"
NEW_TABLES = ("lead_profiles",)


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0068PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0068-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0068-dirs-"))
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
    def _dir(cls, text: str | None, include: bool = True, upto: str | None = None) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < (upto or NAME):
                shutil.copyfile(p, d / p.name)
        if include:
            (d / NAME).write_text(text if text is not None else TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m68_c{type(self)._n:02d}"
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
            "constraints": self._q(db, "select conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
                                       "from pg_constraint where connamespace = 'public'::regnamespace and "
                                       "conrelid::regclass::text not like '%%lead_profiles' order by 1, 2"),
        }

    def _present(self, db: str) -> dict:
        return {
            "table": self._q(db, "select to_regclass('public.lead_profiles')::text"),
            "plans": self._q(db, "select code, limits::text from public.plans order by 1"),
            "metric_check": self._q(db, "select pg_get_constraintdef(oid) from pg_constraint where conname = "
                                        "'tenant_usage_events_metric_check'"),
            "ledger": self._q(db, "select version from public.saas_schema_migrations order by 1"),
        }

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class where relname = "
                                     "'lead_profiles' and relnamespace = 'public'::regnamespace"), [(True, True)])
        self.assertEqual(self._q(db, "select string_agg(privilege_type, ',' order by privilege_type) from "
                                     "information_schema.role_table_grants where table_name = "
                                     "'lead_profiles' and grantee = 'app_backend'"), [("INSERT,SELECT,UPDATE",)])
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name = 'lead_profiles' and grantee in ('anon', "
                                     "'authenticated', 'service_role', 'PUBLIC')"), [(0,)])
        self.assertEqual(self._q(db, "select count(*) from pg_class where relkind = 'S' and relname like "
                                     "'lead_profiles%%'"), [(0,)])
        rows = {r[0]: json.loads(r[1]) for r in self._q(db, "select code, limits::text from public.plans "
                                                             "where code in ('starter', 'growth', 'business')")}
        for code, limits in rows.items():
            self.assertEqual(plans.validate_limits(limits), plans.validate_limits(plans.stored_limits(code, before_0072=True)))
            self.assertEqual(plans.LEAD_QUALIFICATION in limits["features"], code in ("growth", "business"))
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})
        # The usage kind is accepted, and it is not one of the three metered limits.
        t1 = "11111111-1111-4111-8111-111111111111"
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.tenant_usage_events (tenant_id, metric, period, event_key) values "
                      "(%s, 'lead_extractions', '2027-01', 'k')", (t1,))

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        before = self._present(db)
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._present(db), before)

    def test_c03_additive(self):
        db = self._fresh_db()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        after = self._snapshot(db)
        self.assertEqual(after["policies"], before["policies"])
        self.assertEqual(after["grants"], before["grants"])
        self.assertEqual(after["columns"], before["columns"])
        changed = [c for c in after["constraints"] if c not in before["constraints"]]
        self.assertEqual([c[1] for c in changed], ["tenant_usage_events_metric_check"])
        self.assertEqual([c for c in before["constraints"] if c not in after["constraints"]],
                         [c for c in before["constraints"] if c[1] == "tenant_usage_events_metric_check"])

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before = self._present(db)
        err, _, ran = self._install(db, _inject("grant select, insert, update on public.lead_profiles to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._present(db), before)
        self.assertEqual(before["table"], [(None,)])

    def test_c05_tenant_scoped(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        t1, t2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c1 = c.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, 'lp-test-1', 'Fake One') "
                           "returning id", (t1,)).fetchone()[0]
            c2 = c.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, 'lp-test-2', 'Fake Two') "
                           "returning id", (t2,)).fetchone()[0]
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (t1,))
            conn.execute("insert into public.lead_profiles (tenant_id, customer_id, score, temperature) "
                         "values (app.current_tenant_id(), %s, 70, 'hot')", (c1,))
            with self.assertRaises(psycopg.Error):  # a foreign customer id: the composite FK refuses it
                conn.execute("savepoint s")
                conn.execute("insert into public.lead_profiles (tenant_id, customer_id) "
                             "values (app.current_tenant_id(), %s)", (c2,))
            conn.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("savepoint d")
                conn.execute("delete from public.lead_profiles")
            conn.rollback()
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("insert into public.lead_profiles (tenant_id, customer_id, score, temperature) "
                         "values (%s, %s, 70, 'hot')", (t1, c1))
            conn.commit()
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (t2,))
            self.assertEqual(conn.execute("select count(*) from public.lead_profiles").fetchone()[0], 0)
            self.assertEqual(conn.execute("update public.lead_profiles set score = 1").rowcount, 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):  # RLS: another tenant's row
                conn.execute("insert into public.lead_profiles (tenant_id, customer_id) values (%s, %s)", (t1, c1))
            conn.rollback()

    def test_c06_plan_update_keeps_tuned_limits_and_is_idempotent(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("update public.plans set limits = jsonb_set(limits, '{limits,seats}', '9') "
                      "where code = 'growth'")
        self.assertIsNone(self._install(db)[0])
        limits = json.loads(self._q(db, "select limits::text from public.plans where code = 'growth'")[0][0])
        self.assertEqual(limits["limits"]["seats"], 9)
        self.assertIn(plans.LEAD_QUALIFICATION, limits["features"])
        self.assertEqual(limits["features"], sorted(set(limits["features"])))

    def test_c07_fails_closed_without_0066(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("drop table public.tenant_usage_events")
        err, state, ran = self._install(db)
        self.assertEqual((state, ran), ("55000", []))
        self.assertIn("pre-check", err)


class Migration0068PathPg16Tests(_Migration0068PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0068PathPg17Tests(_Migration0068PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0068PathPg18Tests(_Migration0068PathTests, unittest.TestCase):
    MAJOR = 18
