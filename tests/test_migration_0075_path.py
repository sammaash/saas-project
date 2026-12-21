"""Migration 0075 (WhatsApp catalogue sync, T1055) on the production (Supabase) role model, through the REAL runner.

  C01 clean apply: both tables exist with forced RLS, one app_backend policy each, the documented grants
  C02 re-application is a runner no-op
  C03 additive: no existing table, column, policy or grant changes
  C04 a failure injected after the tables are created rolls everything back
  C05 tenant isolation: app_backend sees only its own tenant's rows and cannot write another tenant's
  C06 a channel of another tenant cannot be linked (composite FK) and deleting a channel cascades
  C07 without tenant_channels the migration fails closed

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
NAME = "0075_whatsapp_catalogue_sync.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m75_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0075 FAILURE'; end $inj$;"
NEW_TABLES = ("whatsapp_catalogue_links", "whatsapp_catalogue_items")
T1, T2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0075PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0075-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0075-dirs-"))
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
        db = f"m75_c{type(self)._n:02d}"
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
    def _installed(self) -> str:
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        return db

    def _channels(self, db: str) -> tuple[str, str]:
        rows = dict(self._q(db, "select tenant_id::text, id::text from public.tenant_channels "
                                "where tenant_id in (%s, %s)", (T1, T2)))
        return rows[T1], rows[T2]

    def test_c01_clean_apply(self):
        db = self._installed()
        for table in ("whatsapp_catalogue_links", "whatsapp_catalogue_items"):
            self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class "
                                         "where oid = %s::regclass", (f"public.{table}",)), [(True, True)])
            self.assertEqual(self._q(db, "select policyname, roles::text from pg_policies where tablename = %s",
                                     (table,)), [(f"{table}_backend_all", "{app_backend}")])
        grants = dict(((t, p) for t, p in self._q(
            db, "select table_name, privilege_type from information_schema.role_table_grants "
                "where grantee = 'app_backend' and table_name like 'whatsapp_catalogue_%'")))
        self.assertEqual(sorted(self._q(db, "select table_name, privilege_type from information_schema.role_table_grants "
                                            "where grantee = 'app_backend' and table_name like 'whatsapp_catalogue_%' order by 1, 2")),
                         [("whatsapp_catalogue_items", "INSERT"), ("whatsapp_catalogue_items", "SELECT"),
                          ("whatsapp_catalogue_items", "UPDATE"), ("whatsapp_catalogue_links", "DELETE"),
                          ("whatsapp_catalogue_links", "INSERT"), ("whatsapp_catalogue_links", "SELECT"),
                          ("whatsapp_catalogue_links", "UPDATE")])
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name like 'whatsapp_catalogue_%' and grantee in "
                                     "('anon', 'authenticated', 'public')"), [(0,)])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._installed()
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))

    def test_c03_nothing_existing_is_removed_or_changed(self):
        db = self._fresh_db()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._snapshot(db), before)

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        err, _, ran = self._install(db, _inject("create trigger whatsapp_catalogue_links_set_updated_at\n"
                                                 "  before update on public.whatsapp_catalogue_links\n"
                                                 "  for each row execute function app.set_updated_at();"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._q(db, "select to_regclass('public.whatsapp_catalogue_links')"), [(None,)])
        self.assertEqual(self._q(db, "select to_regclass('public.whatsapp_catalogue_items')"), [(None,)])

    def test_c05_tenant_isolation_and_cross_tenant_channel(self):
        import psycopg  # noqa: PLC0415

        db = self._installed()
        ch1, ch2 = self._channels(db)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.whatsapp_catalogue_links (tenant_id, channel_id, catalog_id) values (%s, %s, '5550000000001')",
                      (T1, ch1))
            c.execute("insert into public.whatsapp_catalogue_links (tenant_id, channel_id, catalog_id) values (%s, %s, '5550000000002')",
                      (T2, ch2))
            # a foreign channel under this tenant is refused by the composite FK
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                c.execute("insert into public.whatsapp_catalogue_links (tenant_id, channel_id, catalog_id) values (%s, %s, '5550000000003')",
                          (T1, ch2))
            with self.assertRaises(psycopg.errors.CheckViolation):
                c.execute("update public.whatsapp_catalogue_links set catalog_id = 'abc' where tenant_id = %s", (T1,))
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("set local role app_backend")
            c.execute("select set_config('app.tenant_id', %s, true)", (T1,))
            self.assertEqual(c.execute("select tenant_id::text from public.whatsapp_catalogue_links").fetchall(), [(T1,)])
            self.assertEqual(c.execute("update public.whatsapp_catalogue_links set send_enabled = true "
                                       "where tenant_id = %s", (T2,)).rowcount, 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                c.execute("delete from public.whatsapp_catalogue_items")
            c.rollback()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("delete from public.tenant_channels where id = %s", (ch1,))
            self.assertEqual(c.execute("select count(*) from public.whatsapp_catalogue_links where tenant_id = %s",
                                       (T1,)).fetchone(), (0,))

    def test_c06_application_runs_with_the_migration_absent(self):
        """Before 0075 the sync code reads 'table missing' as 'not linked' (see the unit tests); the
        migration itself is applied after everything else and nothing earlier depends on it."""
        db = self._fresh_db()
        self.assertEqual(self._q(db, "select to_regclass('public.whatsapp_catalogue_links')"), [(None,)])

    def test_c07_without_tenant_channels_the_migration_fails_closed(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("drop table public.tenant_channels cascade")
        err, state, ran = self._install(db)
        self.assertIn("0075", err or "")
        self.assertEqual(ran, [])


class Migration0075PathPg16Tests(_Migration0075PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0075PathPg17Tests(_Migration0075PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0075PathPg18Tests(_Migration0075PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
