"""Migration 0074 (image header and carousel columns on whatsapp_templates, T1054) through the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser operator is migrated 0001-0072 +
local + seed; every case works on a fresh copy and applies 0074.

  C01 clean apply: the five columns exist; an existing template row is untouched (no header_format, standard,
      no cards); app_backend can use the columns; ledger checksum
  C02 re-application is a runner no-op
  C03 additive: no existing policy, grant or column changes (only the five new columns appear)
  C04 a failure injected after the columns are added rolls everything back
  C05 constraints: carousel is MARKETING only, at most 10 cards, an image header has no text, example images
      are https without credentials, a carousel has no header
  C06 tenant isolation is unchanged: another tenant cannot read or write the media columns
  C07 without 0055 the migration fails closed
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
NAME = "0074_template_media.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m74_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0074 FAILURE'; end $inj$;"
NEW_TABLES = ()
T1, T2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0074PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0074-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0074-dirs-"))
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
        db = f"m74_c{type(self)._n:02d}"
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
    def _seed_template(self, db: str) -> str:
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("insert into public.tenants (id, name, slug, status) values "
                         "(%s, 'Media A', 'media-a', 'active'), (%s, 'Media B', 'media-b', 'active') "
                         "on conflict do nothing", (T1, T2))
            channel = conn.execute(
                "insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, is_default) "
                "values (%s, '700000000074', '800000000074', 'pending', false) returning id", (T1,)).fetchone()[0]
            conn.commit()
        self._channel = str(channel)
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, category, header_text, "
                "body_text, content_hash) values (%s, %s, 'before_0074', 'UTILITY', 'Hi', 'Your order is ready', %s)",
                (T1, self._channel, "0" * 64))
            conn.commit()
        return self._channel

    def test_c01_clean_apply(self):
        db = self._fresh_db()
        self._seed_template(db)
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._q(db, "select column_name from information_schema.columns where table_name = "
                                     "'whatsapp_templates' and column_name in ('header_format', "
                                     "'header_image_url', 'header_image_handle', 'template_type', 'cards') "
                                     "order by 1"),
                         [("cards",), ("header_format",), ("header_image_handle",), ("header_image_url",),
                          ("template_type",)])
        self.assertEqual(self._q(db, "select header_format, header_image_url, template_type, cards::text, "
                                     "header_text from public.whatsapp_templates where name = 'before_0074'"),
                         [(None, None, "standard", "[]", "Hi")])
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (T1,))
            self.assertEqual(conn.execute(
                "update public.whatsapp_templates set header_image_url = 'https://img.example.com/a.jpg', "
                "header_image_handle = '4::h', cards = '[]'::jsonb where name = 'before_0074'").rowcount, 1)
            conn.rollback()
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        before = self._q(db, "select version from public.saas_schema_migrations order by 1")
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._q(db, "select version from public.saas_schema_migrations order by 1"), before)

    def test_c03_only_the_five_columns_are_new(self):
        db = self._fresh_db()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        after = self._snapshot(db)
        self.assertEqual(after["policies"], before["policies"])
        self.assertEqual(after["grants"], before["grants"])
        added = [row for row in after["columns"] if row not in before["columns"]]
        self.assertEqual([r[0] for r in added], ["whatsapp_templates"] * 5)
        self.assertEqual(sorted(r[1] for r in added),
                         ["cards", "header_format", "header_image_handle", "header_image_url", "template_type"])
        self.assertEqual([row for row in before["columns"] if row not in after["columns"]], [])

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        err, _, ran = self._install(db, _inject("add column cards               jsonb not null default '[]'::jsonb;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._q(db, "select count(*) from information_schema.columns where table_name = "
                                     "'whatsapp_templates' and column_name = 'cards'"), [(0,)])

    def test_c05_constraints(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self._seed_template(db)
        self.assertIsNone(self._install(db)[0])
        base = ("insert into public.whatsapp_templates (tenant_id, channel_id, name, category, body_text, "
                "content_hash, {cols}) values (%s, %s, %s, %s, 'body text here', %s, {vals})")
        good = [
            ("c_ok_carousel", "MARKETING", "template_type", "'carousel'"),
            ("c_ok_image", "MARKETING", "header_format, header_image_url", "'IMAGE', 'https://i.example.com/a.jpg'"),
        ]
        bad = [
            ("c_utility_carousel", "UTILITY", "template_type", "'carousel'"),
            ("c_eleven_cards", "MARKETING", "cards", "(select jsonb_agg('{}'::jsonb) from generate_series(1, 11))"),
            ("c_image_with_text", "MARKETING", "header_format, header_text", "'IMAGE', 'text'"),
            ("c_http_image", "MARKETING", "header_image_url", "'http://i.example.com/a.jpg'"),
            ("c_creds_image", "MARKETING", "header_image_url", "'https://user:pw@i.example.com/a.jpg'"),
            ("c_carousel_header", "MARKETING", "template_type, header_text", "'carousel', 'Hi'"),
            ("c_bad_format", "MARKETING", "header_format", "'VIDEO'"),
            ("c_bad_type", "MARKETING", "template_type", "'grid'"),
        ]
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            for name, category, cols, vals in good:
                conn.execute(base.format(cols=cols, vals=vals), (T1, self._channel, name, category, "1" * 64))
            conn.commit()
            for name, category, cols, vals in bad:
                with self.assertRaises(psycopg.errors.CheckViolation, msg=name):
                    conn.execute("savepoint s")
                    try:
                        conn.execute(base.format(cols=cols, vals=vals),
                                     (T1, self._channel, name, category, "2" * 64))
                    finally:
                        conn.execute("rollback to savepoint s")

    def test_c06_tenant_isolation_is_unchanged(self):
        db = self._fresh_db()
        self._seed_template(db)
        self.assertIsNone(self._install(db)[0])
        import psycopg  # noqa: PLC0415

        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (T2,))
            self.assertEqual(conn.execute("select count(*) from public.whatsapp_templates").fetchone()[0], 0)
            self.assertEqual(conn.execute(
                "update public.whatsapp_templates set cards = '[]'::jsonb").rowcount, 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("insert into public.whatsapp_templates (tenant_id, channel_id, name, category, "
                             "body_text, content_hash) values (%s, %s, 'x', 'MARKETING', 'b', %s)",
                             (T1, self._channel, "3" * 64))
            conn.rollback()

    def test_c07_without_0055_the_migration_fails_closed(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("alter table public.whatsapp_templates rename to whatsapp_templates_gone")
        err, state, ran = self._install(db)
        self.assertIn("0055", err or "")
        self.assertEqual(ran, [])


class Migration0074PathPg16Tests(_Migration0074PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0074PathPg17Tests(_Migration0074PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0074PathPg18Tests(_Migration0074PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
