"""Migration 0072 (plan tiers v1.4, T1049) on the production (Supabase) role model, through the REAL runner.

  C01 clean apply: every plan row gains limits.whatsapp_numbers (starter 1, growth 1, business 2), the
      Starter extras price becomes 1200, the index exists, and validate_limits accepts the rows
  C02 re-application is a runner no-op
  C03 additive: no policy, grant or column changes; existing limit keys and Growth / Business prices
      are untouched
  C04 a failure injected after the data updates rolls everything back
  C05 a hand-set Starter price (not 600) and an existing whatsapp_numbers value are never overwritten
  C06 without 0066 / 0033 tables the migration fails closed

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
NAME = "0072_plan_tiers_v14.sql"
from saas import plans  # noqa: E402
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m72_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0072 FAILURE'; end $inj$;"
NEW_TABLES = ("no_new_tables_in_0072",)
T1, T2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0072PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0072-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0072-dirs-"))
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
        db = f"m72_c{type(self)._n:02d}"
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
    def _plans(self, db: str) -> dict:
        import json  # noqa: PLC0415

        rows = self._q(db, "select code, limits::text from public.plans order by code")
        return {code: json.loads(text) for code, text in rows}

    def test_c01_clean_apply(self):
        db = self._fresh_db()
        before = self._plans(db)
        self.assertTrue(all("whatsapp_numbers" not in v["limits"] for v in before.values()))
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        after = self._plans(db)
        self.assertEqual({c: v["limits"]["whatsapp_numbers"] for c, v in after.items()},
                         {"business": 2, "growth": 1, "starter": 1})
        self.assertEqual(after["starter"]["extra_replies_kes_per_1000"], 1200)
        self.assertEqual(after["growth"]["extra_replies_kes_per_1000"], 500)
        self.assertEqual(after["business"]["extra_replies_kes_per_1000"], 400)
        for code, value in after.items():
            self.assertEqual(plans.validate_limits(value), plans.validate_limits(plans.stored_limits(code)))
            self.assertEqual(plans.definition_for(code, value).limits, plans.PLAN_DEFINITIONS[code]["limits"])
        self.assertEqual(self._q(db, "select count(*) from pg_indexes where indexname = 'messages_meta_count_idx'"),
                         [(1,)])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        before = self._plans(db)
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._plans(db), before)

    def test_c03_nothing_existing_is_removed_or_changed(self):
        db = self._fresh_db()
        before, plans_before = self._snapshot(db), self._plans(db)
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._snapshot(db), before)
        for code, value in self._plans(db).items():
            old = plans_before[code]
            self.assertEqual({k: v for k, v in value["limits"].items() if k != "whatsapp_numbers"}, old["limits"])
            self.assertEqual(value["features"], old["features"])

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before = self._plans(db)
        err, _, ran = self._install(db, _inject("where direction = 'outbound' and delivery_status in ('delivered', 'read');"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._plans(db), before)
        self.assertEqual(self._q(db, "select count(*) from pg_indexes where indexname = 'messages_meta_count_idx'"),
                         [(0,)])

    def test_c05_hand_set_values_are_not_overwritten(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("update public.plans set limits = jsonb_set(limits, '{extra_replies_kes_per_1000}', '900') "
                      "where code = 'starter'")
            c.execute("update public.plans set limits = jsonb_set(limits, '{limits,whatsapp_numbers}', '3') "
                      "where code = 'growth'")
        self.assertIsNone(self._install(db)[0])
        after = self._plans(db)
        self.assertEqual(after["starter"]["extra_replies_kes_per_1000"], 900)
        self.assertEqual(after["growth"]["limits"]["whatsapp_numbers"], 3)

    def test_c06_without_the_plans_table_the_migration_fails_closed(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("drop table public.plans cascade")
        err, state, ran = self._install(db)
        self.assertIn("0072", err or "")
        self.assertEqual(ran, [])


class Migration0072PathPg16Tests(_Migration0072PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0072PathPg17Tests(_Migration0072PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0072PathPg18Tests(_Migration0072PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
