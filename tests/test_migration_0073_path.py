"""Migration 0073 (conversation read marks) on the production (Supabase) role model, through the REAL
runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0072 + local + seed by the real runner; every case works on a fresh copy and applies 0073.

  C01 clean apply as the non-superuser: the table starts EMPTY (no backfill), has the documented
      columns, is RLS enabled AND forced with the tenant policy, app_backend holds select/insert/update
      only and no exposed role holds anything; the ledger records the checksum
  C02 re-application is a runner no-op
  C03 additive: no existing message or conversation row, policy, grant or function changes, and no
      trigger is added to any table
  C04 a failure injected after the table is created rolls everything back
  C05 behaviour as the application role under RLS: only for the tenant of the transaction, another
      tenant neither sees, forges nor updates a row, the backend cannot delete, the upsert is
      forward-only, and a row goes with its conversation
  C06 the documented rollback removes the table and nothing else, and the application's own
      statements keep working without it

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
NAME = "0073_conversation_read_marks.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m73_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0073 FAILURE'; end $inj$;"
TABLE = "public.conversation_read_marks"
ROLLBACK = ("drop table public.conversation_read_marks",)
OTHER_FUNCTIONS = ("select p.proname, md5(p.prosrc), p.prosecdef, p.proowner::regrole::text "
                   "from pg_proc p where p.pronamespace = 'app'::regnamespace order by 1, 2")
OTHER_TRIGGERS = ("select tgrelid::regclass::text, tgname from pg_trigger where not tgisinternal "
                  "order by 1, 2")
OTHER_POLICIES = ("select tablename, policyname, cmd, roles::text, qual, with_check from pg_policies "
                  "where schemaname = 'public' and tablename <> 'conversation_read_marks' order by 1, 2")
OTHER_GRANTS = ("select table_name, grantee, privilege_type from information_schema.role_table_grants "
                "where table_schema = 'public' and table_name <> 'conversation_read_marks' order by 1, 2, 3")
MINUTES = ("select conversation_id::text, "
           "(extract(epoch from last_read_at - timestamptz '2026-01-01') / 60)::int "
           f"from {TABLE} order by 1")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0073PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0073-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0073-dirs-"))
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
        db = f"m73_c{type(self)._n:02d}"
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

    def _exists(self, db: str) -> bool:
        return self._q(db, "select to_regclass(%s) is not null", (TABLE,)) == [(True,)]

    def _tenants(self, db: str) -> list[tuple[str, str]]:
        rows = self._q(db, "select t.id::text, (select c.id::text from public.tenant_channels c "
                           "where c.tenant_id = t.id order by c.id limit 1) from public.tenants t "
                           "order by t.id")
        rows = [r for r in rows if r[1] is not None]
        self.assertGreaterEqual(len(rows), 2)
        return rows[:2]

    def _conversation(self, db: str, tenant: str, channel: str, label: str) -> str:
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            customer = c.execute(
                "insert into public.customers (tenant_id, wa_id, name) values (%s, %s, 'Read Test') "
                "returning id", (tenant, f"2547000730{label}")).fetchone()[0]
            return str(c.execute(
                "insert into public.conversations (tenant_id, customer_id, channel_id, status) "
                "values (%s, %s, %s, 'open') returning id", (tenant, customer, channel)).fetchone()[0])

    def _backend(self, db: str, tenant: str | None):
        c = self.cluster.connect(BOOTSTRAP, db)
        c.execute("set local role app_backend")
        if tenant:
            c.execute("select set_config('app.tenant_id', %s, true)", (tenant,))
        return c

    UPSERT = ("insert into public.conversation_read_marks as r "
              "(tenant_id, conversation_id, last_read_at, last_read_by) "
              "values (%s, %s, timestamptz '2026-01-01' + %s * interval '1 minute', %s) "
              "on conflict (tenant_id, conversation_id) do update "
              "set last_read_at = excluded.last_read_at, updated_at = now() "
              "where excluded.last_read_at > r.last_read_at")

    def _fixture(self, db: str):
        (t1, ch1), (t2, ch2) = self._tenants(db)
        a = self._conversation(db, t1, ch1, "01")
        b = self._conversation(db, t2, ch2, "02")
        return (t1, ch1), (t2, ch2), a, b

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_starts_empty_and_is_locked_down(self):
        db = self._fresh_db()
        self._fixture(db)
        self.assertFalse(self._exists(db))
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        self.assertEqual(self._q(db, f"select count(*) from {TABLE}"), [(0,)])      # no backfill
        self.assertEqual(
            self._q(db, "select column_name, data_type, is_nullable from information_schema.columns "
                        "where table_schema = 'public' and table_name = 'conversation_read_marks' "
                        "order by ordinal_position"),
            [("tenant_id", "uuid", "NO"), ("conversation_id", "uuid", "NO"),
             ("last_read_at", "timestamp with time zone", "NO"), ("last_read_by", "uuid", "YES"),
             ("updated_at", "timestamp with time zone", "NO")])
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class "
                                     "where oid = %s::regclass", (TABLE,)), [(True, True)])
        self.assertEqual(
            self._q(db, "select policyname, cmd, roles::text, qual, with_check from pg_policies "
                        "where schemaname = 'public' and tablename = 'conversation_read_marks'"),
            [("conversation_read_marks_backend_all", "ALL", "{app_backend}",
              "(tenant_id = app.current_tenant_id())", "(tenant_id = app.current_tenant_id())")])
        grants = self._q(db, "select grantee, privilege_type from information_schema.role_table_grants "
                             "where table_schema = 'public' and table_name = 'conversation_read_marks' "
                             "and grantee <> %s order by 1, 2", (OPERATOR,))
        self.assertEqual([g for g in grants if g[0] == "app_backend"],
                         [("app_backend", "INSERT"), ("app_backend", "SELECT"), ("app_backend", "UPDATE")])
        self.assertEqual([g for g in grants if g[0] in ("PUBLIC", "public", "anon", "authenticated",
                                                        "service_role")], [])
        self.assertEqual(
            self._q(db, "select confdeltype from pg_constraint where conname = "
                        "'conversation_read_marks_conversation_fkey'"), [("c",)])   # on delete cascade
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))

    def test_c03_additive_nothing_existing_changes(self):
        db = self._fresh_db()
        self._fixture(db)
        rows = ("select (select md5(string_agg(m::text, '|' order by id)) from public.messages m), "
                "(select md5(string_agg(c::text, '|' order by id)) from public.conversations c), "
                "(select count(*) from public.customers)")
        snapshot = lambda: tuple(self._q(db, q) for q in (  # noqa: E731
            rows, OTHER_POLICIES, OTHER_GRANTS, OTHER_FUNCTIONS, OTHER_TRIGGERS))
        before = snapshot()
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(snapshot(), before)

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        err, _, ran = self._install(db, _inject("alter table public.conversation_read_marks force row level security;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertFalse(self._exists(db))
        self.assertEqual(self._q(db, "select count(*) from public.saas_schema_migrations where version = %s",
                                 (NAME,)), [(0,)])

    def test_c05_behaviour_as_the_application_role_under_rls(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        (t1, _ch1), (t2, _ch2), a, b = self._fixture(db)
        self.assertIsNone(self._install(db)[0])
        user = "aaaaaaaa-0000-4000-8000-0000000000aa"

        with self._backend(db, t1) as conn:                                  # own tenant: written
            conn.execute(self.UPSERT, (t1, a, 10, user))
            conn.commit()
        self.assertEqual(dict(self._q(db, MINUTES)), {a: 10})
        with self._backend(db, t1) as conn:                                  # forward only
            conn.execute(self.UPSERT, (t1, a, 4, user))
            conn.commit()
            conn.execute(self.UPSERT, (t1, a, 12, user))
            conn.commit()
            conn.execute(self.UPSERT, (t1, a, 12, user))                      # idempotent
            conn.commit()
        self.assertEqual(dict(self._q(db, MINUTES)), {a: 12})
        with self._backend(db, t2) as conn:                                   # other tenant
            self.assertEqual(conn.execute(f"select count(*) from {TABLE}").fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):     # cannot forge ...
                conn.execute(self.UPSERT, (t1, a, 99, user))
            conn.rollback()
        with self._backend(db, t2) as conn:                                   # ... nor change
            self.assertEqual(conn.execute(
                f"update {TABLE} set last_read_at = now() where conversation_id = %s", (a,)).rowcount, 0)
            conn.rollback()
        with self._backend(db, t1) as conn:                                   # another tenant's chat:
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):       # the composite FK refuses
                conn.execute(self.UPSERT, (t1, b, 1, user))
            conn.rollback()
        with self._backend(db, None) as conn:                                 # no context: nothing
            self.assertEqual(conn.execute(f"select count(*) from {TABLE}").fetchone()[0], 0)
            conn.rollback()
        with self._backend(db, t1) as conn:
            self.assertEqual(conn.execute(
                "select has_table_privilege(%s, 'delete'), has_table_privilege(%s, 'truncate')",
                (TABLE, TABLE)).fetchone(), (False, False))
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"delete from {TABLE}")
            conn.rollback()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:       # goes with its chat
            c.execute("delete from public.conversations where id = %s", (a,))
        self.assertEqual(self._q(db, MINUTES), [])

    def test_c06_the_documented_rollback_removes_only_the_table(self):
        db = self._fresh_db()
        self._fixture(db)
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(OPERATOR, db) as c:
            for statement in ROLLBACK:
                c.execute(statement)
        self.assertFalse(self._exists(db))
        self.assertEqual(self._q(db, "select count(*) from pg_policies where tablename = "
                                     "'conversation_read_marks'"), [(0,)])
        # the application's inbox statements still run (they use today's rule without the table)
        from platform_admin.services import customers  # noqa: PLC0415
        counts = customers._inbox_counts_sql("", use_marks=False, use_read=False)
        self.assertNotIn("conversation_read_marks", counts)
        self.assertEqual(len(self._q(db, "select count(*) from public.conversations")), 1)


class Migration0073PathPg16Tests(_Migration0073PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0073PathPg17Tests(_Migration0073PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0073PathPg18Tests(_Migration0073PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
