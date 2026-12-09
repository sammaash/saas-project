"""Migration 0058 (bookings core) on the production (Supabase) role model, through the REAL runner.

Each class starts its own throwaway cluster (``tests/pg_role_emulation.py``) whose bootstrap superuser
is ``supabase_admin`` and whose ``postgres`` operator is a NON-superuser (CREATEROLE, BYPASSRLS,
database owner). A template database is migrated 0001-0057 + local + seed by the real runner as that
operator; every case works on a fresh copy.

  B01 clean apply as the non-superuser: ``btree_gist`` is created WITHOUT superuser (it is a trusted
      extension), the generated range expressions are accepted as immutable, the ledger records the
      checksum, and every new table has RLS enabled and forced
  B02 re-application is a runner no-op
  B03 the superuser runner path also applies
  B04 a failure injected after the extension, after the tables and at the very end rolls everything
      back: no tables, no extension, no customers columns, ledger unchanged
  B05 the exclusion constraints really work on this server major (double booking and overlapping
      working hours are refused with 23P01) and a service-role/anon/authenticated client has no access
  B06 existing customers keep identity_kind = 'whatsapp'; the migration changed no existing rows,
      tables or constraints besides the two new customers columns and their constraints

Runs on PostgreSQL 16, 17 and 18 (a missing server binary skips locally and fails when
SAAS_REQUIRE_PG<major>_REGRESSION=1, as in CI).

    python -m pytest tests/test_migration_0058_path.py -v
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
NAME = "0058_bookings_core.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m58_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0058 FAILURE'; end $inj$;"
NEW_TABLES = ("booking_services", "booking_staff", "booking_service_staff", "booking_working_hours",
              "booking_time_off", "bookings", "booking_events")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0058PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0058-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0058-dirs-"))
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
        db = f"m58_c{type(self)._n:02d}"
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

    def _present(self, db: str) -> dict:
        return {
            "tables": [r[0] for r in self._q(db, "select relname from pg_class where relname = any(%s)"
                                             " and relnamespace = 'public'::regnamespace order by 1",
                                             (list(NEW_TABLES),))],
            "extension": self._q(db, "select count(*) from pg_extension where extname = 'btree_gist'")[0][0],
            "columns": self._q(db, "select count(*) from information_schema.columns where "
                                   "table_name = 'customers' and column_name in "
                                   "('identity_kind', 'wa_verified_at')")[0][0],
            "type": self._q(db, "select count(*) from pg_type where typname = 'timerange'")[0][0],
            "ledger": self._q(db, "select version from public.saas_schema_migrations order by 1"),
        }

    # ------------------------------------------------------------------ cases
    def test_b01_clean_apply_by_the_non_superuser_runner(self):
        db = self._fresh_db()
        self.assertEqual(self._q(db, "select rolsuper from pg_roles where rolname = %s", (OPERATOR,)),
                         [(False,)])
        self.assertEqual(self._present(db)["extension"], 0)
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        present = self._present(db)
        self.assertEqual(sorted(present["tables"]), sorted(NEW_TABLES))
        self.assertEqual((present["extension"], present["columns"], present["type"]), (1, 2, 1))
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})
        for table in NEW_TABLES:
            self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class "
                                         "where oid = %s::regclass", (f"public.{table}",)),
                             [(True, True)], table)
            self.assertEqual(self._q(db, "select count(*) from pg_policies where tablename = %s and "
                                         "policyname = %s and roles = '{app_backend}'",
                                     (table, f"{table}_backend_all")), [(1,)], table)
            self.assertEqual(self._q(
                db, "select count(*) from information_schema.role_table_grants where table_name = %s "
                    "and grantee in ('anon', 'authenticated', 'service_role', 'PUBLIC')", (table,)),
                [(0,)], table)
            self.assertEqual(self._q(
                db, "select count(*) from information_schema.role_table_grants where table_name = %s "
                    "and grantee = 'app_backend' and privilege_type in ('DELETE', 'TRUNCATE')", (table,)),
                [(0,)], table)
        self.assertEqual(self._q(db, "select count(*) from pg_constraint where contype = 'x' and "
                                     "conname in ('bookings_no_overlap', 'booking_working_hours_no_overlap')"),
                         [(2,)])
        # booking_events is append-only for the backend.
        self.assertEqual(self._q(db, "select string_agg(privilege_type, ',' order by privilege_type) from "
                                     "information_schema.role_table_grants where table_name = "
                                     "'booking_events' and grantee = 'app_backend'"), [("INSERT,SELECT",)])

    def test_b02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))

    def test_b03_superuser_runner_path_also_applies(self):
        db = self._fresh_db()
        err, state, ran = self._install(db, user=BOOTSTRAP)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])

    def test_b04_failure_rolls_everything_back(self):
        for marker in ("create extension if not exists btree_gist;",
                       "comment on column public.customers.wa_verified_at is\n  'Set when an inbound WhatsApp message from this wa_id was first processed.';",
                       "create index booking_events_tenant_idx on public.booking_events (tenant_id, id desc);",
                       "grant usage, select on sequence public.booking_events_id_seq to app_backend;"):
            with self.subTest(after=marker[:40]):
                db = self._fresh_db()
                before = self._present(db)
                err, _, ran = self._install(db, _inject(marker))
                self.assertIsNotNone(err)
                self.assertIn("INJECTED", err)
                self.assertEqual(ran, [])
                self.assertEqual(self._present(db), before)
                self.assertEqual(before["tables"], [])

    def test_b05_constraints_and_client_roles_on_this_server(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        tenant, channel = self._q(db, "select tenant_id, id from public.tenant_channels order by id limit 1")[0]
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            customer = c.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                                 (tenant, "2557" + uuid.uuid4().hex[:8])).fetchone()[0]
            service = c.execute("insert into public.booking_services (tenant_id, name, duration_minutes) "
                                "values (%s, 'Cut', 60) returning id", (tenant,)).fetchone()[0]
            staff = c.execute("insert into public.booking_staff (tenant_id, display_name) values (%s, 'S') "
                              "returning id", (tenant,)).fetchone()[0]

            def booking(start: str, status: str = "confirmed", buffer: int = 0):
                c.execute("insert into public.bookings (tenant_id, reference, customer_id, service_id, "
                          "staff_id, start_at, end_at, buffer_after_minutes, blocked_until, status, source, "
                          "service_name, duration_minutes, idempotency_key) values (%s, %s, %s, %s, %s, "
                          "%s::timestamptz, %s::timestamptz, %s, %s::timestamptz, %s, 'dashboard', 'Cut', "
                          "60, %s)",
                          (tenant, "BK-" + uuid.uuid4().hex[:6].upper().translate(str.maketrans("0189", "ABCD")),
                           customer, service, staff, start, start, buffer, start, status, uuid.uuid4().hex))

            booking("2027-03-08 10:00+00")
            with self.assertRaises(psycopg.errors.ExclusionViolation):
                booking("2027-03-08 10:30+00")
            booking("2027-03-08 11:00+00")                       # touching: allowed
            booking("2027-03-08 10:00+00", status="no_show")     # frees: allowed
            with self.assertRaises(psycopg.errors.ExclusionViolation):
                booking("2027-03-08 08:30+00", buffer=60)        # its buffer runs into the 10:00 booking
            c.execute("insert into public.booking_working_hours (tenant_id, staff_id, weekday, start_time, "
                      "end_time) values (%s, %s, 1, '09:00', '12:00')", (tenant, staff))
            c.execute("insert into public.booking_working_hours (tenant_id, staff_id, weekday, start_time, "
                      "end_time) values (%s, %s, 1, '12:00', '17:00')", (tenant, staff))
            with self.assertRaises(psycopg.errors.ExclusionViolation):
                c.execute("insert into public.booking_working_hours (tenant_id, staff_id, weekday, "
                          "start_time, end_time) values (%s, %s, 1, '11:00', '13:00')", (tenant, staff))
        # Client roles get nothing.
        for role in ("anon", "authenticated", "service_role"):
            with self.cluster.connect(BOOTSTRAP, db) as c:
                c.execute(f"set local role {role}")
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=role):
                    c.execute("select count(*) from public.bookings")

    def test_b06_existing_data_is_untouched(self):
        db = self._fresh_db()
        before = self._q(db, "select count(*), count(*) filter (where wa_id like 'simulator-%') from public.customers")
        # PostgreSQL 18 also lists NOT NULL rules in pg_constraint (contype 'n', named
        # <table>_<column>_not_null); older servers do not. Compare CHECK/FK/unique/exclusion
        # constraints only, and check the new NOT NULL column directly below.
        constraints_before = self._q(db, "select conrelid::regclass::text, conname from pg_constraint where "
                                         "connamespace = 'public'::regnamespace and contype <> 'n' order by 1, 2")
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(before, self._q(db, "select count(*), count(*) filter (where wa_id like 'simulator-%') "
                                             "from public.customers"))
        self.assertEqual(self._q(db, "select count(*) from public.customers where identity_kind <> 'whatsapp' "
                                     "or wa_verified_at is not null"), [(0,)])
        constraints_after = set(self._q(db, "select conrelid::regclass::text, conname from pg_constraint where "
                                            "connamespace = 'public'::regnamespace and contype <> 'n' order by 1, 2"))
        added = constraints_after - set(constraints_before)
        self.assertEqual({n for t, n in added if t == "customers"},
                         {"customers_identity_kind_check", "customers_phone_only_wa_id_check"})
        self.assertTrue(set(constraints_before) <= constraints_after, "no existing constraint was dropped")
        self.assertEqual(self._q(db, "select attnotnull from pg_attribute where attrelid = 'public.customers'::regclass "
                                     "and attname = 'identity_kind'"), [(True,)])


class Migration0058PathPg16Tests(_Migration0058PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0058PathPg17Tests(_Migration0058PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0058PathPg18Tests(_Migration0058PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
