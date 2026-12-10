"""Migration 0061 (staff alerts, daily schedule) on the production (Supabase) role model, through the
REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0060 + local + seed by the real runner; every case works on a fresh copy and applies 0061.

  C01 clean apply (the runner's temporary provisioner membership, exactly what the production
      0057-method wrapper does): booking_staff_digests has RLS enabled AND forced, the app_backend
      policy, select/insert/update only, no client-role grant, a provisioner COLUMN grant on three
      columns only; app.automation_due_tenants() stays provisioner-owned SECURITY DEFINER, executable
      by app_backend only, and includes the digests; the CHECKs accept the staff kinds; ledger
  C02 re-application is a runner no-op
  C03 existing rows survive (a 0060 customer reminder) and a due daily schedule makes its tenant due;
      the new recipient CHECK rejects a staff row without a number and a customer row of the staff kind
  C04 a failure injected late rolls everything back
  C05 the production membership lesson: the operator holds the provisioner with ADMIN only
      (inherit=f, set=f); WITHOUT the temporary membership the apply fails ("must be owner") and
      changes nothing; with it, it succeeds and the membership is back to ADMIN only afterwards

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
NAME = "0061_booking_staff_alerts.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m61_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0061 FAILURE'; end $inj$;"
TABLE = "booking_staff_digests"
MEMBERSHIP = ("select coalesce(string_agg(format('grantor=%s admin=%s inherit=%s set=%s', "
              "g.rolname, m.admin_option, m.inherit_option, m.set_option), ' | ' order by g.rolname), "
              "'none') from pg_catalog.pg_auth_members m join pg_catalog.pg_roles g on g.oid = "
              "m.grantor where m.roleid = 'saas_platform_provisioner'::regrole and m.member = "
              "'" + OPERATOR + "'::regrole")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0061PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0061-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0061-dirs-"))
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
        db = f"m61_c{type(self)._n:02d}"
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
        return self._q(db, "select to_regclass('public.booking_staff_digests') is not null")[0][0]

    def _kind_check(self, db: str, name: str) -> str:
        return self._q(db, "select pg_get_constraintdef(oid) from pg_constraint where conname = %s", (name,))[0][0]

    def _raw_install(self, db: str):
        """Apply WITHOUT the temporary provisioner membership (what the first 0060 production
        package did)."""
        import psycopg  # noqa: PLC0415

        d = self._dir(None)
        with self.cluster.connect(OPERATOR, db) as c:
            try:
                return None, runner.apply_migrations(c, d)
            except psycopg.Error as e:
                c.rollback()
                return (e.diag.message_primary or str(e)), []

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
        self.assertEqual(self._q(db, "select string_agg(column_name::text, ',' order by column_name) "
                                     "from information_schema.column_privileges where table_schema = "
                                     "'public' and table_name = %s and grantee = "
                                     "'saas_platform_provisioner' and privilege_type = 'SELECT'",
                                     (TABLE,)), [("due_at,status,tenant_id",)])
        self.assertEqual(self._q(db, "select has_column_privilege('saas_platform_provisioner', "
                                     "'public.booking_staff_digests', 'wa_number_snapshot', 'select')"),
                         [(False,)])
        self.assertEqual(sorted(r[0] for r in self._q(db, "select policyname from pg_policies where "
                                                          "tablename = %s", (TABLE,))),
                         ["booking_staff_digests_backend_all", "booking_staff_digests_provisioner_select"])
        owner, definer, body = self._q(db, "select pg_get_userbyid(proowner), prosecdef, prosrc from "
                                           "pg_proc where oid = 'app.automation_due_tenants()'::regprocedure")[0]
        self.assertEqual((owner, definer), ("saas_platform_provisioner", True))
        self.assertIn("booking_staff_digests", body)
        self.assertEqual(self._q(db, "select has_function_privilege('app_backend', "
                                     "'app.automation_due_tenants()', 'execute'), "
                                     "has_function_privilege('authenticated', "
                                     "'app.automation_due_tenants()', 'execute')"), [(True, False)])
        self.assertFalse(self._q(db, "select has_schema_privilege('saas_platform_provisioner', 'app', "
                                     "'create')")[0][0])
        self.assertIn("'staff_new_booking'", self._kind_check(db, "booking_reminders_kind_check"))
        events = self._kind_check(db, "automation_events_kind_check")
        for kind in ("quotation_followup", "booking_reschedule", "booking_staff_new_booking",
                     "booking_staff_daily"):
            self.assertIn(f"'{kind}'", events)
        self.assertNotIn("booking_staff", self._kind_check(db, "messaging_automations_kind_check"))
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertTrue(self._exists(db))

    def test_c03_existing_rows_survive_and_a_due_schedule_makes_the_tenant_due(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        tenant = self._q(db, "select id from public.tenants where status = 'active' order by id limit 1")[0][0]
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.automation_events (tenant_id, kind, event) values "
                      "(%s, 'booking_confirmation', 'scheduled')", (tenant,))
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select kind, event from public.automation_events"),
                         [("booking_confirmation", "scheduled")])
        self.assertEqual(self._q(db, "select count(*) from app.automation_due_tenants()"), [(0,)])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            staff = c.execute("insert into public.booking_staff (tenant_id, display_name, wa_number) "
                              "values (%s, 'Tina Test', '+254700000091') returning id",
                              (tenant,)).fetchone()[0]
            c.execute("insert into public.booking_staff_digests (tenant_id, staff_id, schedule_date, "
                      "wa_number_snapshot, due_at) values (%s, %s, current_date, '+254700000091', "
                      "now() - interval '1 minute')", (tenant, staff))
        self.assertEqual(self._q(db, "select * from app.automation_due_tenants()"), [(tenant,)])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            for bad in ("staff_new_booking", "confirmation"):
                with self.subTest(bad), self.assertRaises(psycopg.errors.CheckViolation):
                    c.execute(
                        "insert into public.booking_reminders (tenant_id, booking_id, kind, "
                        "recipient_type, staff_id, customer_id, anchor_start_at, due_at) "
                        "values (%s, gen_random_uuid(), %s, 'staff', %s, gen_random_uuid(), now(), now())",
                        (tenant, bad, staff))

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before_check = self._kind_check(db, "automation_events_kind_check")
        before_ledger = self._q(db, "select version from public.saas_schema_migrations order by 1")
        err, _, ran = self._install(db, _inject("grant execute on function app.automation_due_tenants() to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertFalse(self._exists(db))
        self.assertEqual(self._kind_check(db, "automation_events_kind_check"), before_check)
        self.assertEqual(self._q(db, "select version from public.saas_schema_migrations order by 1"),
                         before_ledger)
        self.assertNotIn("booking_staff_digests", self._q(
            db, "select prosrc from pg_proc where oid = 'app.automation_due_tenants()'::regprocedure")[0][0])

    def test_c05_production_membership_needs_the_temporary_grant(self):
        db = self._fresh_db()
        baseline = self._q(db, MEMBERSHIP)[0][0]
        # exactly production's (Phase P "membership" gate of the 0059/0060 packages)
        self.assertEqual(baseline, "grantor=supabase_admin admin=t inherit=f set=f")
        err, ran = self._raw_install(db)
        self.assertIsNotNone(err)
        self.assertIn("must be owner", err)
        self.assertEqual(ran, [])
        self.assertFalse(self._exists(db))
        self.assertIsNone(self._install(db)[0])
        self.assertTrue(self._exists(db))
        self.assertEqual(self._q(db, MEMBERSHIP)[0][0], baseline)


class Migration0061PathPg16Tests(_Migration0061PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0061PathPg17Tests(_Migration0061PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0061PathPg18Tests(_Migration0061PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
