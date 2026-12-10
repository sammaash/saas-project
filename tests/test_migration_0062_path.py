"""Migration 0062 (handover reason ``booking_request``) on the production (Supabase) role model, through
the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0061 + local + seed by the real runner; every case works on a fresh copy and applies 0062.

  C01 clean apply as the non-superuser: the CHECK is validated, accepts ``booking_request`` and every
      reason it accepted before, still refuses an unknown reason; the ledger records the checksum
  C02 re-application is a runner no-op
  C03 a handover row that existed before survives, unchanged
  C04 a failure injected after the new CHECK is added rolls everything back (the old CHECK stays)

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
NAME = "0062_booking_handover_reason.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m62_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0062 FAILURE'; end $inj$;"
TENANT = "11111111-1111-4111-8111-111111111111"
OLD_REASONS = ("unlisted_product", "unavailable_variant", "custom_order", "customer_request",
               "quotation_request", "delivery_charge", "automation_unavailable")
INSERT = ("insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key, "
          "reason, dedupe_key) values (%s, '254700000031', 'Haircut', 'haircut', %s, %s)")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0062PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0062-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0062-dirs-"))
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
        db = f"m62_c{type(self)._n:02d}"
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

    def _constraint(self, db: str):
        validated, definition = self._q(
            db, "select convalidated, pg_get_constraintdef(oid) from pg_constraint where conrelid = "
                "'public.handover_requests'::regclass and conname = 'handover_requests_reason_check'")[0]
        return validated, sorted(re.findall(r"'(\w+)'::text", definition))

    def _accepts(self, db: str, reason: str) -> bool:
        import psycopg  # noqa: PLC0415

        with self.cluster.connect(BOOTSTRAP, db) as c:
            try:
                c.execute(INSERT, (TENANT, reason, f"probe-{reason}"))
                c.rollback()
                return True
            except psycopg.errors.CheckViolation as e:
                c.rollback()
                # Another CHECK may refuse the probe row (a reason can need other columns); only the
                # reason CHECK matters here.
                return e.diag.constraint_name != "handover_requests_reason_check"

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_accepts_the_new_reason_and_keeps_every_old_one(self):
        db = self._fresh_db()
        self.assertEqual(self._constraint(db), (True, sorted(OLD_REASONS)))
        self.assertFalse(self._accepts(db, "booking_request"))
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._constraint(db), (True, sorted(OLD_REASONS + ("booking_request",))))
        for reason in OLD_REASONS + ("booking_request",):
            self.assertTrue(self._accepts(db, reason), reason)
        self.assertFalse(self._accepts(db, "nonsense"))
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._constraint(db)[1], sorted(OLD_REASONS + ("booking_request",)))

    def test_c03_an_existing_row_survives_unchanged(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute(INSERT, (TENANT, "customer_request", "existing-row"))
            c.commit()
        before = self._q(db, "select reason, status, requested_product from public.handover_requests "
                             "where dedupe_key = 'existing-row'")
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select reason, status, requested_product from "
                                     "public.handover_requests where dedupe_key = 'existing-row'"), before)

    def test_c04_failure_rolls_the_new_check_back(self):
        db = self._fresh_db()
        err, _, ran = self._install(db, _inject("not valid;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._constraint(db), (True, sorted(OLD_REASONS)))
        self.assertEqual(self._q(db, "select count(*) from public.saas_schema_migrations where version = %s",
                                 (NAME,)), [(0,)])


class Migration0062PathPg16Tests(_Migration0062PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0062PathPg17Tests(_Migration0062PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0062PathPg18Tests(_Migration0062PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
