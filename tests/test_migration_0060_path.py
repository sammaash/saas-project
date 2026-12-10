"""Migration 0060 (booking messages) on the production (Supabase) role model, through the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0059 + local + seed by the real runner; every case works on a fresh copy and applies 0060.

  C01 clean apply as the non-superuser: booking_reminders exists with RLS enabled AND forced, the
      app_backend policy, select/insert/update only (no DELETE/TRUNCATE), no client-role grant, the
      provisioner SELECT; app.automation_due_tenants() stays provisioner-owned SECURITY DEFINER and
      app_backend can execute it; the two CHECKs accept the booking kinds; ledger checksum recorded
  C02 re-application is a runner no-op
  C03 existing rows survive: a quotation_followup automation row and event written before 0060 are
      untouched, and the due-tenants function still returns a due quotation follow-up tenant
  C04 a failure injected after the table is created rolls everything back (no table, old CHECKs,
      ledger unchanged)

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
NAME = "0060_booking_automations.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m60_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0060 FAILURE'; end $inj$;"
TABLE = "booking_reminders"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0060PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0060-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0060-dirs-"))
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
        db = f"m60_c{type(self)._n:02d}"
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

    def _grants(self, db: str, table: str = TABLE):
        return self._q(db, "select grantee, string_agg(privilege_type, ',' order by privilege_type) from "
                           "information_schema.role_table_grants where table_name = %s and grantee <> %s group by grantee "
                           "order by 1", (table, OPERATOR))

    def _exists(self, db: str) -> bool:
        return self._q(db, "select to_regclass('public.booking_reminders') is not null")[0][0]

    def _kind_check(self, db: str, name: str) -> str:
        return self._q(db, "select pg_get_constraintdef(oid) from pg_constraint where conname = %s", (name,))[0][0]

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_on_the_production_role_model(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class where "
                                     "relname = %s and relnamespace = 'public'::regnamespace", (TABLE,)),
                         [(True, True)])
        self.assertEqual(dict(self._grants(db)), {"app_backend": "INSERT,SELECT,UPDATE"})
        # the provisioner reads three columns only, never customer/number/message columns
        self.assertEqual(self._q(db, "select string_agg(column_name::text, ',' order by column_name) "
                                     "from information_schema.column_privileges where table_schema = "
                                     "'public' and table_name = %s and grantee = "
                                     "'saas_platform_provisioner' and privilege_type = 'SELECT'",
                                     (TABLE,)), [("due_at,status,tenant_id",)])
        self.assertEqual(self._q(db, "select has_column_privilege('saas_platform_provisioner', "
                                     "'public.booking_reminders', 'wa_number_snapshot', 'select'), "
                                     "has_column_privilege('saas_platform_provisioner', "
                                     "'public.booking_reminders', 'customer_id', 'select')"),
                         [(False, False)])
        self.assertEqual(sorted(r[0] for r in self._q(db, "select policyname from pg_policies where "
                                                          "tablename = %s", (TABLE,))),
                         ["booking_reminders_backend_all", "booking_reminders_provisioner_select"])
        owner, definer = self._q(db, "select pg_get_userbyid(proowner), prosecdef from pg_proc where "
                                     "oid = 'app.automation_due_tenants()'::regprocedure")[0]
        self.assertEqual((owner, definer), ("saas_platform_provisioner", True))
        self.assertEqual(self._q(db, "select has_function_privilege('app_backend', "
                                     "'app.automation_due_tenants()', 'execute'), "
                                     "has_function_privilege('authenticated', "
                                     "'app.automation_due_tenants()', 'execute')"), [(True, False)])
        for name in ("messaging_automations_kind_check", "automation_events_kind_check"):
            definition = self._kind_check(db, name)
            for kind in ("quotation_followup", "restock", "booking_confirmation", "booking_reminder_24h",
                         "booking_reminder_2h", "booking_cancellation", "booking_reschedule"):
                self.assertIn(f"'{kind}'", definition)
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertTrue(self._exists(db))

    def test_c03_existing_rows_survive_and_due_tenants_still_works(self):
        db = self._fresh_db()
        tenant = self._q(db, "select id from public.tenants where status = 'active' order by id limit 1")[0][0]
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.messaging_automations (tenant_id, kind, enabled) values "
                      "(%s, 'quotation_followup', true)", (tenant,))
            c.execute("insert into public.automation_events (tenant_id, kind, event) values "
                      "(%s, 'restock', 'attention')", (tenant,))
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select kind, enabled from public.messaging_automations"),
                         [("quotation_followup", True)])
        self.assertEqual(self._q(db, "select kind, event from public.automation_events"),
                         [("restock", "attention")])
        self.assertEqual(self._q(db, "select count(*) from app.automation_due_tenants()"), [(0,)])

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before_check = self._kind_check(db, "messaging_automations_kind_check")
        before_ledger = self._q(db, "select version from public.saas_schema_migrations order by 1")
        err, _, ran = self._install(db, _inject("grant select, insert, update on public.booking_reminders to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertFalse(self._exists(db))
        self.assertEqual(self._kind_check(db, "messaging_automations_kind_check"), before_check)
        self.assertNotIn("booking_confirmation", before_check)
        self.assertEqual(self._q(db, "select version from public.saas_schema_migrations order by 1"),
                         before_ledger)


class Migration0060PathPg16Tests(_Migration0060PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0060PathPg17Tests(_Migration0060PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0060PathPg18Tests(_Migration0060PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
