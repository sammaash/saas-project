"""Migration 0047 on the production (Supabase) role model, through the REAL migration runner.

Requirements: S6_MIGRATION_FINALISATION_STAGE_2/0047_UPDATED_REQUIREMENTS.md section 5
("Migration"); independent review condition C3. Repository form of the evidence harness
``S6_0047_MIGRATION_EVIDENCE/tools/mig47_path.py`` -- the same cases M01-M09 with the same pass
criteria, now on PostgreSQL 17 and 18 as ordinary tests.

Each class starts its own throwaway cluster (``tests/pg_role_emulation.py``): bootstrap superuser
``supabase_admin`` and a NON-superuser ``postgres`` operator (CREATEROLE/CREATEDB/BYPASSRLS), as
production. A template database is migrated 0001-0046 + local + seed by the real runner as the
non-superuser operator, then legacy handover rows in every live-release state are added. Every case
works on a fresh copy. Fault-injected variants are generated copies; the real file is never modified.

  M01 clean apply by the non-superuser runner
  M02 checksum recorded = sha256(file)[:16]; a modified file is refused afterwards
  M03 no table rewrite of handover_requests; legacy rows intact and valid
  M04 failure injected mid-file: full rollback, state identical
  M05 failure injected right after the DELETE revoke: rollback restores DELETE
  M06 failure injected at the very end: full rollback
  M07 re-application: runner no-op; direct re-execution refused, state unchanged
  M08 lock profile of the migration transaction (AccessExclusiveLock on handover_requests)
  M09 the superuser runner path also applies cleanly
  M10 (OpenAI review C1-2) exact privilege matrix after the NON-superuser apply, against the
      emulated Supabase default privileges
  M11 (OpenAI review A1-3) dependency drift of app.active_member_role(uuid) is refused by the
      preflight, with full rollback
  M12 (OpenAI review C1-3) privilege drift is refused by the fail-closed check, with full rollback

"Full rollback" here means (OpenAI review C2-2) that the covered state is identical before and
after: the objects 0047 touches, plus the whole public/app catalogue (relations, functions,
ACLs, RLS flags), every policy, default ACLs, schemas, roles, memberships and the migration
ledger. Catalogues outside that set are not compared.

Run:
    python -m pytest tests/test_migration_0047_path.py -v
Set SAAS_REQUIRE_PG17_REGRESSION=1 / SAAS_REQUIRE_PG18_REGRESSION=1 to fail instead of skip when a
server version is not installed.
"""
from __future__ import annotations

import hashlib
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
NAME = "0047_staff_notification_fencing.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m47_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0047 FAILURE'; end $inj$;"


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


def _diff(a: dict, b: dict) -> dict:
    return {k: {"before": a[k], "after": b[k]} for k in a if a[k] != b[k]}


class _Migration0047PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0047-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0047-dirs-"))
        cls.addClassCleanup(shutil.rmtree, cls.workdir, ignore_errors=True)
        cls._n = 0
        with cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {TEMPLATE} owner {OPERATOR}")
        with cls.cluster.connect(OPERATOR, TEMPLATE) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                runner.apply_migrations(c, cls._dir(None, include_0047=False))
                c.execute("select set_config('saas.allow_dev_data', 'on', false)")  # as run_migrations.main()
                runner.apply_all(c, REPO / "db" / "local", "local")
                runner.apply_all(c, REPO / "db" / "seeds", "seed")
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        # Legacy handover rows in every live-release state (pre-0047 data, inserted as the owner).
        with cls.cluster.connect(BOOTSTRAP, TEMPLATE, autocommit=True) as c:
            tenant = c.execute("select id from public.tenants order by id limit 1").fetchone()[0]
            for i, st in enumerate(("pending", "notified", "failed", "in_progress", "resolved")):
                c.execute(
                    "insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key,"
                    " dedupe_key, reason, status, attempts) values (%s, %s, 'Cake', %s, %s, 'unlisted_product', %s, %s)",
                    (tenant, f"25470000{i:04d}", f"legacy-{i}", f"legacy-dk-{i}", st, 1 if st != "pending" else 0))
            cls.template_ledger = c.execute("select count(*) from public.saas_schema_migrations").fetchone()[0]

    # ------------------------------------------------------------------ helpers
    @classmethod
    def _dir(cls, text: str | None, include_0047: bool = True) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < NAME:
                shutil.copyfile(p, d / p.name)
        if include_0047:
            (d / NAME).write_text(text if text is not None else TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m47_c{type(self)._n:02d}"
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")
            c.execute(f"create database {db} template {TEMPLATE} owner {OPERATOR}")
        self.addCleanup(self._drop_db, db)
        return db

    def _drop_db(self, db: str) -> None:
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")

    def _install(self, db: str, text: str | None = None, user: str = OPERATOR):
        """Apply 0001-0046 + the given 0047 text exactly as run_migrations.main() does."""
        import psycopg  # noqa: PLC0415

        d = self._dir(text)
        with self.cluster.connect(user, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                return None, None, runner.apply_migrations(c, d)
            except psycopg.Error as e:
                c.rollback()
                return (e.diag.message_primary or str(e)), e.sqlstate, []
            except SystemExit as e:
                c.rollback()
                return str(e), "SystemExit", []
            finally:
                if granted:
                    runner.release_provisioner_access(c)

    def _snapshot(self, db: str) -> dict:
        """Security/schema state that 0047 changes (everything compared by value)."""
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            def q(sql):
                return [tuple(r) for r in c.execute(sql).fetchall()]
            return {
                "handover_columns": q("select attname, format_type(atttypid, atttypmod), attnotnull from pg_attribute"
                                      " where attrelid = 'public.handover_requests'::regclass and attnum > 0"
                                      " and not attisdropped order by attnum"),
                "handover_constraints": q("select conname, pg_get_constraintdef(oid), convalidated from pg_constraint"
                                          " where conrelid = 'public.handover_requests'::regclass order by conname"),
                "handover_triggers": q("select tgname from pg_trigger where tgrelid = 'public.handover_requests'::regclass"
                                       " and not tgisinternal order by 1"),
                "handover_policies": q("select polname, polroles::regrole[]::text from pg_policy"
                                       " where polrelid = 'public.handover_requests'::regclass order by 1"),
                "handover_indexes": q("select indexname from pg_indexes where tablename = 'handover_requests' order by 1"),
                "handover_acl": q("select coalesce(relacl::text, '') from pg_class"
                                  " where oid = 'public.handover_requests'::regclass"),
                "staff_actions_table": q("select to_regclass('public.handover_staff_actions')::text"),
                "app_functions": q("select p.oid::regprocedure::text, pg_get_userbyid(p.proowner),"
                                   " coalesce(p.proacl::text, 'default') from pg_proc p"
                                   " join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'app' order by 1"),
                "backend_delete": q("select has_table_privilege('app_backend', 'public.handover_requests', 'DELETE')"),
                "ledger": q("select version, checksum from public.saas_schema_migrations order by version"),
                "roles": q("select rolname from pg_roles order by 1"),
                "memberships": q("select r.rolname, m.rolname from pg_auth_members a join pg_roles r on r.oid = a.roleid"
                                 " join pg_roles m on m.oid = a.member order by 1, 2"),
                "handover_rows": q("select dedupe_key, status, attempts from public.handover_requests order by dedupe_key"),
                # OpenAI review C2-2: wider inventory, so "rolled back" covers the whole public/app
                # catalogue (relations, functions, ACLs), all policies and default ACLs -- not only
                # the objects 0047 is expected to touch. Still not every catalogue in the cluster.
                "catalogue_relations": q("select n.nspname, c.relname, c.relkind, coalesce(c.relacl::text, ''),"
                                         " c.relrowsecurity, c.relforcerowsecurity from pg_class c"
                                         " join pg_namespace n on n.oid = c.relnamespace"
                                         " where n.nspname in ('public', 'app') order by 1, 2"),
                "catalogue_functions": q("select p.oid::regprocedure::text, pg_get_userbyid(p.proowner),"
                                         " coalesce(p.proacl::text, ''), md5(pg_get_functiondef(p.oid)) from pg_proc p"
                                         " join pg_namespace n on n.oid = p.pronamespace"
                                         " where n.nspname in ('public', 'app') and p.prokind in ('f', 'p') order by 1"),
                "all_policies": q("select polrelid::regclass::text, polname, pg_get_expr(polqual, polrelid),"
                                  " pg_get_expr(polwithcheck, polrelid) from pg_policy order by 1, 2"),
                "default_acls": q("select defaclrole::regrole::text, coalesce(defaclnamespace::regnamespace::text, ''),"
                                  " defaclobjtype, defaclacl::text from pg_default_acl order by 1, 2, 3"),
                "schemas": q("select nspname, coalesce(nspacl::text, '') from pg_namespace order by 1"),
            }

    def _assert_rolled_back(self, text: str) -> None:
        db = self._fresh_db()
        before = self._snapshot(db)
        err, state, ran = self._install(db, text)
        after = self._snapshot(db)
        self.assertIsNotNone(err)
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(_diff(before, after), {})
        self.assertEqual(after["backend_delete"], [(True,)])  # 0046 state: DELETE still held

    # ------------------------------------------------------------------ cases
    def test_m00_cluster_reproduces_the_production_role_model(self):
        self.assertTrue(self.cluster.server_version.startswith(f"{self.MAJOR}."), self.cluster.server_version)
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            self.assertEqual(c.execute("select rolsuper, rolcreaterole, rolbypassrls from pg_roles"
                                       " where rolname = %s", (OPERATOR,)).fetchone(), (False, True, True))
        self.assertGreaterEqual(self.template_ledger, 46)

    def test_m01_clean_apply_by_the_non_superuser_runner(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        s = self._snapshot(db)
        self.assertEqual(s["backend_delete"], [(False,)])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            owner = c.execute("select pg_get_userbyid(proowner) from pg_proc"
                              " where proname = 'platform_handover_staff_action'").fetchone()
        self.assertEqual(owner, ("saas_platform_provisioner",))

    def test_m02_checksum_recorded_and_a_modified_file_is_refused(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            recorded = c.execute("select checksum from public.saas_schema_migrations where version = %s",
                                 (NAME,)).fetchone()[0]
        self.assertEqual(recorded, hashlib.sha256(TEXT.encode("utf-8")).hexdigest()[:16])
        err, state, _ = self._install(db, TEXT + "\n-- edited\n")
        self.assertEqual(state, "SystemExit")
        self.assertIn("modified after it was applied", err)

    def test_m03_no_rewrite_and_legacy_rows_intact(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            node = c.execute("select pg_relation_filenode('public.handover_requests')").fetchone()[0]
            rows = c.execute("select id, status, attempts, updated_at from public.handover_requests order by id").fetchall()
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute("select pg_relation_filenode('public.handover_requests')").fetchone()[0], node)
            self.assertEqual(c.execute("select id, status, attempts, updated_at from public.handover_requests"
                                       " order by id").fetchall(), rows)
            self.assertEqual(c.execute("select count(*) from public.handover_requests where notify_by_worker")
                             .fetchone()[0], 0)
            self.assertEqual(c.execute("select count(*) from pg_constraint where conrelid ="
                                       " 'public.handover_requests'::regclass and not convalidated").fetchone()[0], 0)
        self.assertGreaterEqual(len(rows), 5)

    def test_m04_failure_mid_file_rolls_back_completely(self):
        self._assert_rolled_back(_inject("  for each row execute function app.enforce_handover_staff_action_actor();"))

    def test_m05_failure_after_the_delete_revoke_restores_delete(self):
        self._assert_rolled_back(_inject("revoke delete on public.handover_requests from app_backend;"))

    def test_m06_failure_at_the_very_end_rolls_back_completely(self):
        self._assert_rolled_back(TEXT.rstrip("\n") + "\n" + INJECTED + "\n")

    def test_m07_reapplication_is_a_noop_and_direct_reexecution_is_refused(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        s1 = self._snapshot(db)
        err, _, ran = self._install(db)
        self.assertIsNone(err)
        self.assertEqual(ran, [])
        self.assertEqual(_diff(s1, self._snapshot(db)), {})
        with self.cluster.connect(OPERATOR, db) as c:
            with self.assertRaises(psycopg.Error):
                psycopg.ClientCursor(c).execute(TEXT)
            c.rollback()
        self.assertEqual(_diff(s1, self._snapshot(db)), {})

    def test_m08_lock_profile_holds_access_exclusive_on_handover_requests(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        with self.cluster.connect(OPERATOR, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                psycopg.ClientCursor(c).execute(TEXT)
                modes = [r[0] for r in c.execute(
                    "select l.mode from pg_locks l join pg_class k on k.oid = l.relation"
                    " where l.pid = pg_backend_pid() and l.granted and k.relname = 'handover_requests'"
                    " and k.relnamespace = 'public'::regnamespace").fetchall()]
            finally:
                c.rollback()
                if granted:
                    runner.release_provisioner_access(c)
        self.assertIn("AccessExclusiveLock", modes)

    def test_m09_superuser_runner_path_also_applies(self):
        db = self._fresh_db()
        err, state, ran = self._install(db, user=BOOTSTRAP)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])

    # ------------------------------------------------------------------ OpenAI review round 1
    BASE_PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")

    @property
    def TABLE_PRIVS(self):  # noqa: N802 -- OpenAI review A2-1: MAINTAIN exists from PG17
        return self.BASE_PRIVS + (("MAINTAIN",) if self.MAJOR >= 17 else ())

    ROLES = ("app_backend", "saas_platform_provisioner", "saas_platform_admin", "anon", "authenticated",
             "service_role", "authenticator")
    PLATFORM_FN = "app.platform_handover_staff_action(uuid, uuid, text, text, text)"
    EPA_FUNCTIONS = ("app.enforce_webhook_event_lease()", "app.reject_reconciliation_change()",
                     "app.enforce_reconciliation_actor()", "app.enforce_message_dispatch()",
                     "app.enforce_quotation_delivery_dispatch()", "app.enforce_intent_insert()",
                     "app.enforce_delivery_intent_insert()", "app.reject_handover_staff_action_change()",
                     "app.enforce_handover_staff_action_actor()", "app.enforce_handover_insert()",
                     "app.enforce_handover_notification()")

    def _table_privs(self, c, table):
        return {role: {p for p in self.TABLE_PRIVS
                       if c.execute("select has_table_privilege(%s, %s, %s)", (role, table, p)).fetchone()[0]}
                for role in self.ROLES}

    def test_m10_exact_privilege_matrix_after_the_non_superuser_apply(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            before = self._table_privs(c, "public.handover_requests")
            member_role_acl = c.execute("select proacl::text from pg_proc"
                                        " where oid = 'app.active_member_role(uuid)'::regprocedure").fetchone()
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            # audit table: exactly SELECT+INSERT for the backend and the provisioner; nothing else for anyone
            staff = self._table_privs(c, "public.handover_staff_actions")
            self.assertEqual(staff, {r: ({"SELECT", "INSERT"} if r in ("app_backend", "saas_platform_provisioner")
                                         else set()) for r in self.ROLES})
            self.assertEqual(c.execute("select count(*) from pg_class c cross join lateral aclexplode(c.relacl) x"
                                       " where c.oid = 'public.handover_staff_actions'::regclass and x.grantee = 0")
                             .fetchone()[0], 0)
            self.assertEqual(c.execute("select relrowsecurity, relforcerowsecurity from pg_class"
                                       " where oid = 'public.handover_staff_actions'::regclass").fetchone(), (True, True))
            # handover_requests: only the two intended changes (backend DELETE gone, provisioner column access)
            after = self._table_privs(c, "public.handover_requests")
            expected = {r: set(p) for r, p in before.items()}
            expected["app_backend"].discard("DELETE")
            self.assertEqual(after, expected)
            self.assertTrue({"SELECT", "INSERT", "UPDATE"} <= after["app_backend"])
            columns = {col: (c.execute("select has_column_privilege('saas_platform_provisioner',"
                                       " 'public.handover_requests', %s, 'SELECT')", (col,)).fetchone()[0],
                             c.execute("select has_column_privilege('saas_platform_provisioner',"
                                       " 'public.handover_requests', %s, 'UPDATE')", (col,)).fetchone()[0])
                       for col in ("id", "tenant_id", "status", "notify_by_worker", "last_staff_action_id",
                                   "updated_at", "notify_claim_token", "notify_outcome_token", "details")}
            self.assertEqual(columns, {"id": (True, False), "tenant_id": (True, False), "status": (True, True),
                                       "notify_by_worker": (True, True), "last_staff_action_id": (False, True),
                                       "updated_at": (False, True), "notify_claim_token": (False, False),
                                       "notify_outcome_token": (False, False), "details": (False, False)})
            # platform function: owner + saas_platform_admin only
            grantees = [r[0] for r in c.execute(
                "select coalesce(g.rolname, 'PUBLIC') from pg_proc p"
                " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
                " left join pg_roles g on g.oid = x.grantee"
                " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner"
                " order by 1", (self.PLATFORM_FN,)).fetchall()]
            self.assertEqual(grantees, ["saas_platform_admin"])
            # EPA-O1: trigger functions executable by their owner only
            for fn in self.EPA_FUNCTIONS:
                self.assertEqual(c.execute(
                    "select count(*) from pg_proc p"
                    " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
                    " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner",
                    (fn,)).fetchone()[0], 0, fn)
            # 0047 does not touch the 0046 dependency
            self.assertEqual(c.execute("select proacl::text from pg_proc"
                                       " where oid = 'app.active_member_role(uuid)'::regprocedure").fetchone(),
                             member_role_acl)

    def _assert_refused(self, prepare_sql: list[str], expected: str, text: str | None = None) -> None:
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            for sql in prepare_sql:
                c.execute(sql)
        before = self._snapshot(db)
        err, state, ran = self._install(db, text)
        self.assertIsNotNone(err)
        self.assertIn(expected, err)
        self.assertEqual(ran, [])
        self.assertEqual(_diff(before, self._snapshot(db)), {})

    def test_m11_dependency_drift_is_refused_by_the_preflight(self):
        fn = "app.active_member_role(uuid)"
        for label, sql in (
                ("missing", [f"drop function {fn}"]),
                ("invoker", [f"alter function {fn} security invoker"]),
                ("owner", [f"alter function {fn} owner to {OPERATOR}"]),
                ("search_path", [f"alter function {fn} reset search_path"]),
                ("backend_execute", [f"revoke execute on function {fn} from app_backend"])):
            with self.subTest(drift=label):
                self._assert_refused(sql, "0047 preflight")

    def test_m12_privilege_drift_is_refused_by_the_fail_closed_check(self):
        anchor = "revoke delete on public.handover_requests from app_backend;"
        for label, injected in (
                ("anon_select", "grant select on public.handover_staff_actions to anon;"),
                ("public_select", "grant select on public.handover_staff_actions to public;"),
                ("provisioner_update", "grant update on public.handover_staff_actions to saas_platform_provisioner;"),
                ("fn_authenticated", f"grant execute on function {self.PLATFORM_FN} to authenticated;"),
                ("provisioner_delete", "grant delete on public.handover_requests to saas_platform_provisioner;"),
                # OpenAI review round 2: authenticator (C2-1) and MAINTAIN (A2-1)
                ("authenticator_select", "grant select on public.handover_staff_actions to authenticator;"),
                ("backend_maintain", "grant maintain on public.handover_staff_actions to app_backend;")):
            with self.subTest(drift=label):
                assert TEXT.count(anchor) == 1
                i = TEXT.index(anchor) + len(anchor)
                self._assert_refused([], "0047:", TEXT[:i] + "\n" + injected + "\n" + TEXT[i:])


class Migration0047PathPg17Tests(_Migration0047PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0047PathPg18Tests(_Migration0047PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
