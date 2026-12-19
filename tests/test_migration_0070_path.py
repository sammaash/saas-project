"""Migration 0070 (WhatsApp coexistence, T1041) on the production (Supabase) role model, through the REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0069 + local + seed by the real runner; every case works on a fresh copy and applies 0070.

  C01 clean apply: the import table has forced RLS and app_backend holds exactly SELECT + INSERT + UPDATE,
      nothing for anon/authenticated/service_role/PUBLIC; the new columns and the resolver exist (owned by
      the provisioner, EXECUTE only to app_backend); the ledger has the checksum
  C02 re-application is a runner no-op
  C03 additive: no existing grant or column changes; the only new policies are the import table's and the
      provisioner's read-only one on signup sessions; only the three new constraints appear
  C04 a failure injected after the table is created rolls everything back
  C05 the import table is tenant-scoped (another tenant's row is invisible and cannot be written) and a
      record cannot be attached to another tenant's channel (composite FK)
  C06 imported messages do not move the "waiting" marks; live ones still do; a recompute excludes them
  C07 the resolver returns a pending or active coexistence channel, and nothing else
  C08 without 0065 the migration fails closed
  C09 existing rows are untouched (imported_from is NULL, requested_mode is NULL)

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
from pg_role_emulation import BOOTSTRAP, OPERATOR, SupabaseRoleCluster  # noqa: E402

MIGRATIONS_DIR = REPO / "db" / "migrations"
NAME = "0070_whatsapp_coexistence.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m70_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0070 FAILURE'; end $inj$;"
NEW_TABLES = ("whatsapp_history_imports", "whatsapp_history_chunks")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0070PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0070-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0070-dirs-"))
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
        db = f"m70_c{type(self)._n:02d}"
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
                                       "conrelid::regclass::text not like '%%whatsapp_history_%%' order by 1, 2"),
        }

    # ------------------------------------------------------------------ cases
    T1 = "11111111-1111-4111-8111-111111111111"
    T2 = "22222222-2222-4222-8222-222222222222"
    CH1 = "c0000000-0000-4000-8000-000000000001"
    CH2 = "c0000000-0000-4000-8000-000000000002"

    def _present(self, db: str) -> dict:
        return {
            "table": self._q(db, "select to_regclass('public.whatsapp_history_imports')::text"),
            "imported_from": self._q(db, "select count(*) from information_schema.columns where "
                                         "table_name = 'messages' and column_name = 'imported_from'"),
            "resolver": self._q(db, "select to_regprocedure('app.resolve_whatsapp_coexistence_channel(text)')::text"),
            "ledger": self._q(db, "select version from public.saas_schema_migrations order by 1"),
        }

    def test_c01_clean_apply(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class where relname = "
                                     "'whatsapp_history_imports' and relnamespace = 'public'::regnamespace"),
                         [(True, True)])
        self.assertEqual(self._q(db, "select string_agg(privilege_type, ',' order by privilege_type) from "
                                     "information_schema.role_table_grants where table_name = "
                                     "'whatsapp_history_imports' and grantee = 'app_backend'"),
                         [("INSERT,SELECT,UPDATE",)])
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name = 'whatsapp_history_imports' and grantee in ('anon', "
                                     "'authenticated', 'service_role', 'PUBLIC')"), [(0,)])
        self.assertEqual(self._q(db, "select proowner::regrole::text, prosecdef from pg_proc where proname = "
                                     "'resolve_whatsapp_coexistence_channel'"),
                         [("saas_platform_provisioner", True)])
        self.assertEqual(self._q(db, "select has_function_privilege('app_backend', "
                                     "'app.resolve_whatsapp_coexistence_channel(text)', 'execute'), "
                                     "has_function_privilege('anon', "
                                     "'app.resolve_whatsapp_coexistence_channel(text)', 'execute'), "
                                     "has_function_privilege('authenticated', "
                                     "'app.resolve_whatsapp_coexistence_channel(text)', 'execute')"),
                         [(True, False, False)])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations"
                                          " where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c01b_chunk_staging_table(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class where relname = "
                                     "'whatsapp_history_chunks' and relnamespace = 'public'::regnamespace"),
                         [(True, True)])
        self.assertEqual(self._q(db, "select string_agg(privilege_type, ',' order by privilege_type) from "
                                     "information_schema.role_table_grants where table_name = "
                                     "'whatsapp_history_chunks' and grantee = 'app_backend'"),
                         [("INSERT,SELECT,UPDATE",)])
        self.assertEqual(self._q(db, "select count(*) from information_schema.role_table_grants where "
                                     "table_name = 'whatsapp_history_chunks' and grantee in ('anon', "
                                     "'authenticated', 'service_role', 'PUBLIC')"), [(0,)])
        self.assertEqual(self._q(db, "select proowner::regrole::text, prosecdef from pg_proc where proname = "
                                     "'whatsapp_history_chunk_tenants'"),
                         [("saas_platform_provisioner", True)])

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
        self.assertEqual(after["grants"], before["grants"])
        new_policies = [p for p in after["policies"] if p not in before["policies"]]
        self.assertEqual([p[1] for p in new_policies], ["whatsapp_signup_sessions_provisioner_resolve"])
        self.assertEqual([p for p in before["policies"] if p not in after["policies"]], [])
        self.assertEqual([c for c in after["columns"] if c not in before["columns"]],
                         [("messages", "imported_from", "text"),
                          ("whatsapp_signup_sessions", "requested_mode", "text")])
        self.assertEqual([c for c in before["columns"] if c not in after["columns"]], [])
        self.assertEqual(sorted(c[1] for c in after["constraints"] if c not in before["constraints"]),
                         ["messages_imported_from_check", "whatsapp_signup_sessions_requested_mode_check"])
        self.assertEqual([c for c in before["constraints"] if c not in after["constraints"]], [])

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before = self._present(db)
        err, _, ran = self._install(db, _inject(
            "grant select, insert, update on public.whatsapp_history_imports to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._present(db), before)
        self.assertEqual(before["table"], [(None,)])

    def test_c05_tenant_scoped(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (self.T1,))
            conn.execute("insert into public.whatsapp_history_imports (tenant_id, channel_id) "
                         "values (app.current_tenant_id(), %s)", (self.CH1,))
            conn.execute("savepoint s")
            with self.assertRaises(psycopg.Error):  # another tenant's channel: the composite FK refuses it
                conn.execute("insert into public.whatsapp_history_imports (tenant_id, channel_id) "
                             "values (app.current_tenant_id(), %s)", (self.CH2,))
            conn.execute("rollback to savepoint s")
            conn.execute("savepoint d")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("delete from public.whatsapp_history_imports")
            conn.rollback()
        with self.cluster.connect(BOOTSTRAP, db) as conn:
            conn.execute("insert into public.whatsapp_history_imports (tenant_id, channel_id) values (%s, %s)",
                         (self.T1, self.CH1))
            conn.commit()
            conn.execute("set local role app_backend")
            conn.execute("select set_config('app.tenant_id', %s, true)", (self.T2,))
            self.assertEqual(conn.execute("select count(*) from public.whatsapp_history_imports").fetchone()[0], 0)
            self.assertEqual(conn.execute("update public.whatsapp_history_imports set message_count = 1").rowcount, 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):  # RLS: another tenant's row
                conn.execute("insert into public.whatsapp_history_imports (tenant_id, channel_id) values (%s, %s)",
                             (self.T1, self.CH1))
            conn.rollback()

    def _conversation(self, db: str) -> tuple[str, str]:
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            cu = c.execute("insert into public.customers (tenant_id, wa_id) values (%s, 'coex-test-1') "
                           "returning id", (self.T1,)).fetchone()[0]
            cv = c.execute("insert into public.conversations (tenant_id, customer_id, channel_id) values "
                           "(%s, %s, %s) returning id", (self.T1, cu, self.CH1)).fetchone()[0]
        return str(cu), str(cv)

    def test_c06_imported_messages_do_not_move_the_marks(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        _, cv = self._conversation(db)
        insert = ("insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                  "provider_message_id, body_text, received_at, imported_from) values "
                  "(%s, %s, %s, %s, %s, %s, 'x', %s, %s)")
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute(insert, (self.T1, self.CH1, cv, "inbound", "customer", "w-imp-1", "2026-01-01T10:00:00Z", "history"))
            self.assertEqual(c.execute("select count(*) from public.conversation_message_marks").fetchone()[0], 0)
            c.execute(insert, (self.T1, self.CH1, cv, "inbound", "customer", "w-live-1", "2026-06-01T10:00:00Z", None))
            c.execute(insert, (self.T1, self.CH1, cv, "outbound", "staff", "w-imp-2", "2026-07-01T10:00:00Z", "history"))
            marks = c.execute("select last_inbound_at::text, last_outbound_at from "
                              "public.conversation_message_marks").fetchall()
            self.assertEqual(marks, [("2026-06-01 10:00:00+00", None)])
            # a recompute (an update of received_at) keeps ignoring the imported rows
            c.execute("update public.messages set received_at = '2026-06-02T10:00:00Z' where provider_message_id = 'w-live-1'")
            marks = c.execute("select last_inbound_at::text, last_outbound_at from "
                              "public.conversation_message_marks").fetchall()
            self.assertEqual(marks, [("2026-06-02 10:00:00+00", None)])

    def test_c07_resolver(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        phone1 = self._q(db, "select phone_number_id from public.tenant_channels where id = %s", (self.CH1,))[0][0]
        def resolve():
            with self.cluster.connect(BOOTSTRAP, db) as conn:
                conn.execute("set local role app_backend")
                rows = conn.execute("select tenant_id::text, channel_id::text from "
                                    "app.resolve_whatsapp_coexistence_channel(%s)", (phone1,)).fetchall()
                conn.rollback()
                return rows
        self.assertEqual(resolve(), [])  # connected the ordinary way: never returned
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, status, "
                      "coexistence, channel_id) values (%s, %s, %s, 'ready', true, %s)",
                      (self.T1, "aaaaaaaa-0000-4000-8000-000000000001", "a" * 64, self.CH1))
        self.assertEqual(resolve(), [(self.T1, self.CH1)])
        for status in ("pending", "active"):
            with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
                c.execute("update public.tenant_channels set status = %s where id = %s", (status, self.CH1))
            self.assertEqual(resolve(), [(self.T1, self.CH1)], status)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("update public.tenant_channels set status = 'disabled' where id = %s", (self.CH1,))
        self.assertEqual(resolve(), [])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("update public.tenant_channels set status = 'active' where id = %s", (self.CH1,))
            c.execute("update public.tenants set status = 'suspended' where id = %s", (self.T1,))
        self.assertEqual(resolve(), [])

    def test_c08_fails_closed_without_0065(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("drop table public.conversation_message_marks cascade")
        err, state, ran = self._install(db)
        self.assertEqual((state, ran), ("55000", []))
        self.assertIn("pre-check", err)

    def test_c09_existing_rows_are_untouched(self):
        db = self._fresh_db()
        _, cv = self._conversation(db)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                      "provider_message_id) values (%s, %s, %s, 'inbound', 'customer', 'w-old-1')",
                      (self.T1, self.CH1, cv))
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select count(*) from public.messages where imported_from is not null"), [(0,)])
        self.assertEqual(self._q(db, "select count(*) from public.whatsapp_signup_sessions where "
                                     "requested_mode is not null"), [(0,)])


class Migration0070PathPg16Tests(_Migration0070PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0070PathPg17Tests(_Migration0070PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0070PathPg18Tests(_Migration0070PathTests, unittest.TestCase):
    MAJOR = 18
