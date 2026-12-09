"""Migration 0059 (bookings removals) on the production (Supabase) role model, through the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0058 + local + seed by the real runner; every case works on a fresh copy and applies 0059.

  C01 clean apply as the non-superuser: ``app_backend`` holds DELETE on EXACTLY ``booking_service_staff``
      and ``booking_time_off``, still no DELETE or TRUNCATE on any other bookings table, and
      ``booking_events`` stays select + insert only; the ledger records the checksum
  C02 re-application is a runner no-op
  C03 the migration changes nothing but those two grants (policies, RLS flags, other grants, columns)
  C04 a failure injected after the first grant rolls it back (no DELETE anywhere, ledger unchanged)

Runs on PostgreSQL 16, 17 and 18 (a missing server binary skips locally and fails when
SAAS_REQUIRE_PG<major>_REGRESSION=1, as in CI).
"""

from __future__ import annotations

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
from pg_role_emulation import BOOTSTRAP, OPERATOR, SupabaseRoleCluster  # noqa: E402

MIGRATIONS_DIR = REPO / "db" / "migrations"
NAME = "0059_bookings_removals.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m59_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0059 FAILURE'; end $inj$;"
NEW_TABLES = ("booking_services", "booking_staff", "booking_service_staff", "booking_working_hours",
              "booking_time_off", "bookings", "booking_events")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0059PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0059-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0059-dirs-"))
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
        db = f"m59_c{type(self)._n:02d}"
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

    def _deletes(self, db: str):
        return [r[0] for r in self._q(
            db, "select table_name from information_schema.role_table_grants where grantee = 'app_backend' "
                "and privilege_type = 'DELETE' and table_name = any(%s) order by 1", (list(NEW_TABLES),))]

    def _snapshot(self, db: str) -> dict:
        return {
            "policies": self._q(db, "select tablename, policyname, cmd, roles::text, qual, with_check from "
                                    "pg_policies where tablename = any(%s) order by 1, 2", (list(NEW_TABLES),)),
            "rls": self._q(db, "select relname, relrowsecurity, relforcerowsecurity from pg_class where "
                               "relname = any(%s) and relnamespace = 'public'::regnamespace order by 1",
                           (list(NEW_TABLES),)),
            "grants": self._q(db, "select table_name, grantee, privilege_type from "
                                  "information_schema.role_table_grants where table_name = any(%s) and "
                                  "privilege_type <> 'DELETE' order by 1, 2, 3", (list(NEW_TABLES),)),
            "columns": self._q(db, "select table_name, column_name, data_type from information_schema.columns "
                                   "where table_name = any(%s) order by 1, 2", (list(NEW_TABLES),)),
        }

    def _present(self, db: str) -> dict:
        return {
            "deletes": self._deletes(db),
            "ledger": self._q(db, "select version from public.saas_schema_migrations order by 1"),
        }

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_grants_delete_on_exactly_two_tables(self):
        db = self._fresh_db()
        self.assertEqual(self._deletes(db), [])
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._deletes(db), ["booking_service_staff", "booking_time_off"])
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name = any(%s) and privilege_type = 'TRUNCATE' and grantee = 'app_backend'",
                                 (list(NEW_TABLES),)), [(0,)])
        self.assertEqual(self._q(db, "select string_agg(privilege_type, ',' order by privilege_type) from "
                                     "information_schema.role_table_grants where table_name = "
                                     "'booking_events' and grantee = 'app_backend'"), [("INSERT,SELECT",)])
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name = any(%s) and grantee in ('anon', 'authenticated', "
                                     "'service_role', 'PUBLIC')", (list(NEW_TABLES),)), [(0,)])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._deletes(db), ["booking_service_staff", "booking_time_off"])

    def test_c03_nothing_but_the_two_grants_changes(self):
        db = self._fresh_db()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._snapshot(db), before)

    def test_c04_failure_rolls_the_grants_back(self):
        db = self._fresh_db()
        before = self._present(db)
        err, _, ran = self._install(db, _inject("grant delete on public.booking_service_staff to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._present(db), before)
        self.assertEqual(before["deletes"], [])


class Migration0059PathPg16Tests(_Migration0059PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0059PathPg17Tests(_Migration0059PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0059PathPg18Tests(_Migration0059PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
