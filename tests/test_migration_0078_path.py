"""Migration 0078 (phone push notifications: push_devices, push_deliveries, app.push_active_tenants) on the
production (Supabase) role model, through the REAL runner (T1105).

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is migrated
0001-0077 + local + seed by the real runner; every case works on a fresh copy and applies 0078.

  C01 clean apply as the non-superuser: both tables start EMPTY, RLS enabled AND forced with one tenant
      policy each (devices also the provisioner read policy), app_backend holds select/insert/update/delete
      and no truncate, no exposed role holds anything, the function is owned by the provisioner and
      executable by app_backend only; the ledger records the checksum
  C02 re-application is a runner no-op
  C03 additive: no existing row, policy, grant, function or trigger changes
  C04 a failure injected after the tables are created rolls everything back
  C05 behaviour as the application role under RLS: one tenant only, unique endpoint per member, one
      delivery per (device, event key), the composite foreign keys, a device goes with its member, and the
      due-tenants function returns tenant ids only (active businesses with an enabled device)
  C06 the documented rollback removes the new objects and nothing else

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
NAME = "0078_web_push_devices.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m78_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0078 FAILURE'; end $inj$;"
TABLE = "public.push_devices"
TABLES = ("push_devices", "push_deliveries")
ROLLBACK = ("drop function app.push_release_endpoint(uuid, text, text)", "drop function app.push_active_tenants()", "drop table public.push_deliveries",
            "drop table public.push_devices")
OTHER_FUNCTIONS = ("select p.proname, md5(p.prosrc), p.prosecdef, p.proowner::regrole::text "
                   "from pg_proc p where p.pronamespace = 'app'::regnamespace and p.proname not in ('push_active_tenants', 'push_release_endpoint') order by 1, 2")
OTHER_TRIGGERS = ("select tgrelid::regclass::text, tgname from pg_trigger where not tgisinternal "
                  "order by 1, 2")
OTHER_POLICIES = ("select tablename, policyname, cmd, roles::text, qual, with_check from pg_policies "
                  "where schemaname = 'public' and tablename not in ('push_devices', 'push_deliveries') order by 1, 2")
OTHER_GRANTS = ("select table_name, grantee, privilege_type from information_schema.role_table_grants "
                "where table_schema = 'public' and table_name not in ('push_devices', 'push_deliveries') order by 1, 2, 3")
MINUTES = ("select conversation_id::text, "
           "(extract(epoch from last_read_at - timestamptz '2026-01-01') / 60)::int "
           f"from {TABLE} order by 1")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0078PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0078-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0078-dirs-"))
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
        db = f"m78_c{type(self)._n:02d}"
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

    def _x(self, db: str, sql: str, params=()) -> None:
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute(sql, params or None)

    def _users(self, db: str, tenant: str) -> list[str]:
        return [r[0] for r in self._q(db, "select user_id::text from public.tenant_users where tenant_id = %s "
                                          "and status = 'active' order by role, user_id", (tenant,))]

    def _backend(self, db: str, tenant: str | None):
        c = self.cluster.connect(BOOTSTRAP, db)
        c.execute("set local role app_backend")
        if tenant:
            c.execute("select set_config('app.tenant_id', %s, true)", (tenant,))
        return c

    INSERT = ("insert into public.push_devices (tenant_id, user_id, endpoint, p256dh, auth) "
              "values (%s, %s, %s, %s, %s) returning id")

    def _device(self, conn, tenant: str, user: str, tag: str):
        return str(conn.execute(self.INSERT, (tenant, user, f"https://fcm.googleapis.com/fcm/send/fake-{tag}",
                                              "p" * 40, "a" * 20)).fetchone()[0])

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_starts_empty_and_is_locked_down(self):
        db = self._fresh_db()
        self.assertEqual(self._q(db, "select to_regclass('public.push_devices') is not null"), [(False,)])
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        for table in TABLES:
            self.assertEqual(self._q(db, f"select count(*) from public.{table}"), [(0,)])      # no backfill
            self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class "
                                         "where oid = %s::regclass", (f"public.{table}",)), [(True, True)])
            grants = self._q(db, "select grantee, privilege_type from information_schema.role_table_grants "
                                 "where table_schema = 'public' and table_name = %s and grantee <> %s "
                                 "order by 1, 2", (table, OPERATOR))
            self.assertEqual([g[1] for g in grants if g[0] == "app_backend"],
                             ["DELETE", "INSERT", "SELECT", "UPDATE"])
            self.assertEqual([g for g in grants if g[0] in ("PUBLIC", "public", "anon", "authenticated",
                                                            "service_role")], [])
        self.assertEqual(
            self._q(db, "select policyname, cmd, roles::text, qual, with_check from pg_policies "
                        "where schemaname = 'public' and tablename = 'push_deliveries'"),
            [("push_deliveries_backend_all", "ALL", "{app_backend}",
              "(tenant_id = app.current_tenant_id())", "(tenant_id = app.current_tenant_id())")])
        self.assertEqual(
            sorted(r[0] for r in self._q(db, "select policyname from pg_policies where schemaname = 'public' "
                                              "and tablename = 'push_devices'")),
            ["push_devices_backend_all", "push_devices_provisioner_select", "push_devices_provisioner_update"])
        self.assertEqual(self._q(db, "select p.proowner::regrole::text, p.prosecdef, "
                                     "has_function_privilege('app_backend', p.oid, 'execute'), "
                                     "has_function_privilege('anon', p.oid, 'execute'), "
                                     "has_function_privilege('authenticated', p.oid, 'execute') "
                                     "from pg_proc p where p.oid = 'app.push_active_tenants()'::regprocedure"),
                         [("saas_platform_provisioner", True, True, False, False)])
        self.assertEqual(
            self._q(db, "select pg_get_constraintdef(oid) from pg_constraint where conname = "
                        "'push_devices_member_fkey'"),
            [("FOREIGN KEY (tenant_id, user_id) REFERENCES tenant_users(tenant_id, user_id) ON DELETE CASCADE",)])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))

    def test_c03_additive_nothing_existing_changes(self):
        db = self._fresh_db()
        rows = ("select (select count(*) from public.tenants), (select count(*) from public.tenant_users), "
                "(select md5(string_agg(u::text, '|' order by id)) from public.tenant_users u)")
        snapshot = lambda: tuple(self._q(db, q) for q in (  # noqa: E731
            rows, OTHER_POLICIES, OTHER_GRANTS, OTHER_FUNCTIONS, OTHER_TRIGGERS))
        before = snapshot()
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(snapshot(), before)

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        err, _, ran = self._install(db, _inject("grant select, insert, update, delete on public.push_deliveries to app_backend;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._q(db, "select to_regclass('public.push_devices') is not null, "
                                     "to_regclass('public.push_deliveries') is not null, "
                                     "to_regprocedure('app.push_active_tenants()') is not null"),
                         [(False, False, False)])
        self.assertEqual(self._q(db, "select count(*) from public.saas_schema_migrations where version = %s",
                                 (NAME,)), [(0,)])

    def test_c05_behaviour_as_the_application_role_under_rls(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        (t1, _c1), (t2, _c2) = self._tenants(db)
        user1, user2 = self._users(db, t1)[-1], self._users(db, t2)[0]  # t1: the staff member (an owner cannot be removed)
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(self._q(db, "select * from app.push_active_tenants()"), [])
        with self._backend(db, t1) as conn:                                   # own tenant: written
            device = self._device(conn, t1, user1, "one")
            conn.execute("insert into public.push_deliveries (tenant_id, device_id, event_key, status) "
                         "values (%s, %s, 'person:fake-1', 'claimed')", (t1, device))
            with self.assertRaises(psycopg.errors.UniqueViolation):           # one event key, one device, once
                conn.execute("insert into public.push_deliveries (tenant_id, device_id, event_key, status) "
                             "values (%s, %s, 'person:fake-1', 'claimed')", (t1, device))
            conn.rollback()
        with self._backend(db, t1) as conn:
            device = self._device(conn, t1, user1, "one")
            with self.assertRaises(psycopg.errors.UniqueViolation):           # endpoint unique per tenant + user
                self._device(conn, t1, user1, "one")
            conn.rollback()
        with self._backend(db, t1) as conn:
            self._device(conn, t1, user1, "one")
            conn.commit()
        with self._backend(db, t2) as conn:                                   # the other tenant sees nothing
            for table in TABLES:
                self.assertEqual(conn.execute(f"select count(*) from public.{table}").fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):     # cannot forge a row for tenant one
                self._device(conn, t1, user1, "forged")
            conn.rollback()
        with self._backend(db, t2) as conn:                                   # ... nor change or delete one
            self.assertEqual(conn.execute("update public.push_devices set disabled = true").rowcount, 0)
            self.assertEqual(conn.execute("delete from public.push_devices").rowcount, 0)
            conn.rollback()
        with self._backend(db, t2) as conn:                                   # a member of another business
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                self._device(conn, t2, user1, "alien")
            conn.rollback()
        with self._backend(db, None) as conn:                                 # no context: nothing
            self.assertEqual(conn.execute("select count(*) from public.push_devices").fetchone()[0], 0)
            conn.rollback()
        with self._backend(db, t1) as conn:
            self.assertEqual(conn.execute("select has_table_privilege('public.push_devices', 'truncate')").fetchone(),
                             (False,))
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("truncate public.push_devices")
            conn.rollback()
        # the due-tenants function: tenant ids only, enabled devices of ACTIVE businesses
        self.assertEqual(self._q(db, "select f::text from app.push_active_tenants() f"), [(t1,)])
        with self._backend(db, t1) as conn:
            self.assertEqual(conn.execute("select count(*) from app.push_active_tenants()").fetchone()[0], 1)
            conn.execute("update public.push_devices set disabled = true")
            conn.commit()
        self.assertEqual(self._q(db, "select * from app.push_active_tenants()"), [])
        self._x(db, "update public.push_devices set disabled = false")
        self._x(db, "update public.tenants set status = 'suspended' where id = %s", (t1,))
        self.assertEqual(self._q(db, "select * from app.push_active_tenants()"), [])
        self._x(db, "update public.tenants set status = 'active' where id = %s", (t1,))
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:       # a device goes with its member
            c.execute("delete from public.tenant_users where tenant_id = %s and user_id = %s", (t1, user1))
        self.assertEqual(self._q(db, "select count(*) from public.push_devices"), [(0,)])
        self.assertEqual(self._q(db, "select count(*) from public.push_deliveries"), [(0,)])

    def test_c06_the_documented_rollback_removes_only_the_new_objects(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(OPERATOR, db) as c:
            for statement in ROLLBACK:
                c.execute(statement)
        self.assertEqual(self._q(db, "select to_regclass('public.push_devices') is not null, "
                                     "to_regclass('public.push_deliveries') is not null, "
                                     "to_regprocedure('app.push_active_tenants()') is not null"),
                         [(False, False, False)])
        self.assertEqual(self._q(db, "select count(*) from pg_policies where tablename like 'push_%'"), [(0,)])
        # the older pumps' functions still answer
        self.assertEqual(self._q(db, "select count(*) from app.automation_due_tenants()")[0][0] >= 0, True)


class Migration0078PathPg16Tests(_Migration0078PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0078PathPg17Tests(_Migration0078PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0078PathPg18Tests(_Migration0078PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
