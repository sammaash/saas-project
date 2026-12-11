"""Migration 0063 (booking follow-up and rebook kinds) on the production (Supabase) role model, through
the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0062 + local + seed by the real runner; every case works on a fresh copy and applies 0063.

  C01 clean apply as the non-superuser: the three kind CHECKs are validated, accept ``followup`` /
      ``rebook`` (``booking_followup`` / ``booking_rebook``) and every kind they accepted before, still
      refuse an unknown kind; both indexes exist; the ledger records the checksum
  C02 re-application is a runner no-op
  C03 rows that existed before survive unchanged and still pass the widened checks; no function,
      policy or grant changed (the due-tenants function is byte-identical)
  C04 a failure injected after the first CHECK is added rolls everything back
  C05 a follow-up is a customer row (the 0061 recipient check holds) and the database allows one
      follow-up per booking
  C06 a due follow-up row makes its tenant due through the unchanged function

Runs on PostgreSQL 16, 17 and 18 (a missing server binary skips locally and fails when
SAAS_REQUIRE_PG<major>_REGRESSION=1, as in CI).
"""

from __future__ import annotations

import re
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
NAME = "0063_booking_followup_rebook.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m63_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0063 FAILURE'; end $inj$;"
TENANT = "11111111-1111-4111-8111-111111111111"
OLD_WORK = ("confirmation", "reminder_24h", "reminder_2h", "cancellation", "reschedule",
            "staff_new_booking")
NEW_WORK = ("followup", "rebook")
OLD_AUTOMATIONS = ("quotation_followup", "restock", "booking_confirmation", "booking_reminder_24h",
                   "booking_reminder_2h", "booking_cancellation", "booking_reschedule")
NEW_AUTOMATIONS = ("booking_followup", "booking_rebook")
OLD_EVENTS = OLD_AUTOMATIONS + ("booking_staff_new_booking", "booking_staff_daily")
CHECKS = (("booking_reminders", "booking_reminders_kind_check", OLD_WORK, NEW_WORK),
          ("messaging_automations", "messaging_automations_kind_check", OLD_AUTOMATIONS, NEW_AUTOMATIONS),
          ("automation_events", "automation_events_kind_check", OLD_EVENTS, NEW_AUTOMATIONS))
DUE_FUNCTION = "select prosrc, proowner::regrole::text, prosecdef from pg_proc where oid = 'app.automation_due_tenants()'::regprocedure"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0063PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0063-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0063-dirs-"))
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
        db = f"m63_c{type(self)._n:02d}"
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")
            c.execute(f"create database {db} template {TEMPLATE} owner {OPERATOR}")
        self.addCleanup(self._drop_db, db)
        return db

    def _drop_db(self, db: str) -> None:
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")

    def _install(self, db: str, text: str | None = None):
        import psycopg  # noqa: PLC0415

        d = self._dir(text)
        with self.cluster.connect(OPERATOR, db) as c:
            granted = runner.ensure_provisioner_access(c)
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

    def _kinds(self, db: str, table: str, name: str):
        validated, definition = self._q(
            db, "select convalidated, pg_get_constraintdef(oid) from pg_constraint where conrelid = "
                "%s::regclass and conname = %s", (f"public.{table}", name))[0]
        return validated, sorted(re.findall(r"'(\w+)'::text", definition))

    def _index(self, db: str, name: str) -> bool:
        return bool(self._q(db, "select 1 from pg_indexes where schemaname = 'public' and indexname = %s",
                            (name,)))

    def _booking(self, db: str) -> tuple[str, str, str]:
        """(tenant, customer, booking) of a fictional booking inserted straight into the copy."""
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            tenant = c.execute("select id from public.tenants where status = 'active' order by id limit 1").fetchone()[0]
            customer = c.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, "
                                 "'254700000031', 'Amina Test') returning id", (tenant,)).fetchone()[0]
            service = c.execute("insert into public.booking_services (tenant_id, name, duration_minutes) "
                                "values (%s, 'Haircut', 60) returning id", (tenant,)).fetchone()[0]
            staff = c.execute("insert into public.booking_staff (tenant_id, display_name) values (%s, "
                              "'Tina Test') returning id", (tenant,)).fetchone()[0]
            booking = c.execute(
                "insert into public.bookings (tenant_id, reference, customer_id, service_id, staff_id, "
                "start_at, end_at, blocked_until, status, source, service_name, duration_minutes, "
                "idempotency_key) values (%s, 'BK-MIGRAT', %s, %s, %s, now() - interval '1 day', "
                "now() - interval '23 hours', now() - interval '23 hours', 'completed', 'dashboard', "
                "'Haircut', 60, 'key-migration-0063-test') returning id", (tenant, customer, service, staff)).fetchone()[0]
        return str(tenant), str(customer), str(booking)

    def _reminder(self, db: str, kind: str, ids: tuple[str, str, str], *, minutes: int = 1):
        tenant, customer, booking = ids
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            return c.execute(
                "insert into public.booking_reminders (tenant_id, booking_id, kind, customer_id, "
                "anchor_start_at, due_at) select %s, id, %s, %s, start_at, now() - make_interval(mins => %s) "
                "from public.bookings where id = %s returning id", (tenant, kind, customer, minutes, booking)
            ).fetchone()[0]

    def _accepts(self, db: str, table: str, kind: str, ids: tuple[str, str, str]) -> bool:
        import psycopg  # noqa: PLC0415

        tenant, customer, booking = ids
        sql = {"booking_reminders": ("insert into public.booking_reminders (tenant_id, booking_id, kind, "
                                     "customer_id, anchor_start_at, due_at) values (%s, %s, %s, %s, now(), now())",
                                     (tenant, booking, kind, customer)),
               "messaging_automations": ("insert into public.messaging_automations (tenant_id, kind) "
                                         "values (%s, %s)", (tenant, kind)),
               "automation_events": ("insert into public.automation_events (tenant_id, kind, event) "
                                     "values (%s, %s, 'probe')", (tenant, kind))}[table]
        with self.cluster.connect(BOOTSTRAP, db) as c:
            try:
                c.execute(*sql)
                c.rollback()
                return True
            except psycopg.errors.CheckViolation as e:
                c.rollback()
                return not (e.diag.constraint_name or "").endswith("_kind_check")

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_widens_the_checks_and_adds_the_indexes(self):
        db = self._fresh_db()
        ids = self._booking(db)
        for table, name, old, new in CHECKS:
            self.assertEqual(self._kinds(db, table, name), (True, sorted(old)))
            for kind in new:
                self.assertFalse(self._accepts(db, table, kind, ids), (table, kind))
        self.assertFalse(self._index(db, "ux_booking_reminders_followup_once"))
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        for table, name, old, new in CHECKS:
            self.assertEqual(self._kinds(db, table, name), (True, sorted(old + new)), name)
            for kind in old + new:
                self.assertTrue(self._accepts(db, table, kind, ids), (table, kind))
            self.assertFalse(self._accepts(db, table, "nonsense", ids), table)
        self.assertTrue(self._index(db, "ux_booking_reminders_followup_once"))
        self.assertTrue(self._index(db, "bookings_customer_service_idx"))
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._kinds(db, "booking_reminders", "booking_reminders_kind_check")[1],
                         sorted(OLD_WORK + NEW_WORK))

    def test_c03_existing_rows_survive_and_nothing_else_changes(self):
        db = self._fresh_db()
        ids = self._booking(db)
        tenant = ids[0]
        reminder = self._reminder(db, "confirmation", ids)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.messaging_automations (tenant_id, kind, enabled) values "
                      "(%s, 'booking_reminder_24h', true)", (tenant,))
            c.execute("insert into public.automation_events (tenant_id, kind, event) values "
                      "(%s, 'booking_staff_daily', 'scheduled')", (tenant,))
        snapshot = ("select (select count(*) from pg_policies where schemaname = 'public'), "
                    "(select count(*) from information_schema.role_table_grants where table_schema = 'public'), "
                    "(select count(*) from pg_class where relnamespace = 'public'::regnamespace and relrowsecurity), "
                    "(select count(*) from pg_class where relnamespace = 'public'::regnamespace and relforcerowsecurity)")
        before = (self._q(db, snapshot), self._q(db, DUE_FUNCTION))
        rows_before = self._q(db, "select kind, status from public.booking_reminders")
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select kind, status from public.booking_reminders"), rows_before)
        self.assertEqual(self._q(db, "select kind, enabled from public.messaging_automations"),
                         [("booking_reminder_24h", True)])
        self.assertEqual(self._q(db, "select kind, event from public.automation_events"),
                         [("booking_staff_daily", "scheduled")])
        self.assertEqual((self._q(db, snapshot), self._q(db, DUE_FUNCTION)), before)   # additive: no function, policy or grant change
        self.assertEqual(self._q(db, "select id from public.booking_reminders"), [(reminder,)])

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before = self._kinds(db, "booking_reminders", "booking_reminders_kind_check")
        err, _, ran = self._install(db, _inject("'staff_new_booking', 'followup', 'rebook'));"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._kinds(db, "booking_reminders", "booking_reminders_kind_check"), before)
        self.assertFalse(self._index(db, "ux_booking_reminders_followup_once"))
        self.assertEqual(self._q(db, "select count(*) from public.saas_schema_migrations where version = %s",
                                 (NAME,)), [(0,)])

    def test_c05_a_followup_is_a_customer_row_and_only_one_is_allowed_per_booking(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        ids = self._booking(db)
        tenant, customer, booking = ids
        self._reminder(db, "followup", ids)
        self._reminder(db, "rebook", ids)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            with self.assertRaises(psycopg.errors.UniqueViolation):
                c.execute("insert into public.booking_reminders (tenant_id, booking_id, kind, customer_id, "
                          "anchor_start_at, due_at) values (%s, %s, 'followup', %s, now(), now())",
                          (tenant, booking, customer))
            staff = c.execute("select id from public.booking_staff where tenant_id = %s", (tenant,)).fetchone()[0]
            for kind in NEW_WORK:       # never a staff row (kind/recipient check of 0061)
                with self.assertRaises(psycopg.errors.CheckViolation):
                    c.execute("insert into public.booking_reminders (tenant_id, booking_id, kind, "
                              "recipient_type, staff_id, wa_number_snapshot, customer_id, anchor_start_at, "
                              "due_at) values (%s, %s, %s, 'staff', %s, '+254700000091', %s, now(), now())",
                              (tenant, booking, kind, staff, customer))

    def test_c06_a_due_followup_makes_the_tenant_due_through_the_unchanged_function(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select count(*) from app.automation_due_tenants()"), [(0,)])
        ids = self._booking(db)
        self._reminder(db, "rebook", ids)
        self.assertEqual(self._q(db, "select id::text from app.automation_due_tenants() id"), [(ids[0],)])


class Migration0063PathPg16Tests(_Migration0063PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0063PathPg17Tests(_Migration0063PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0063PathPg18Tests(_Migration0063PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
