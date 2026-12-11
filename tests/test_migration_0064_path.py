"""Migration 0064 (customer identity aliases) on the production (Supabase) role model, through the
REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0063 + local + seed by the real runner; every case works on a fresh copy and applies
0064.

  C01 clean apply as the non-superuser: both tables exist with RLS enabled AND forced, one
      tenant-keyed policy each, app_backend holds only the intended grants (no DELETE; the audit is
      insert-only), the exposed Supabase roles hold nothing; the ledger records the checksum
  C02 re-application is a runner no-op
  C03 additive: no row is written (no backfill), no existing policy, function or grant changes
      (the due-tenants function is byte-identical); the one existing-table change is
      broadcast_recipients (nullable merged_from_customer_id + the unique key made partial)
  C03b the relaxed broadcast key: still unique for ordinary rows, a marked (merged) row may repeat
  C04 a failure injected after the first table is created rolls everything back
  C05 behaviour as the real application role under RLS: an alias is unique per tenant, the same
      alias may exist in two tenants, a cross-tenant alias is refused, malformed identifiers are
      refused, a merge is audited once per merged customer
  C06 the documented rollback restores the previous catalogue exactly (tables, column, constraint)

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
NAME = "0064_customer_identity_aliases.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m64_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0064 FAILURE'; end $inj$;"
TABLES = ("customer_identity_aliases", "customer_identity_merges")
TENANT_A = "11111111-1111-4111-8111-111111111111"
TENANT_B = "22222222-2222-4222-8222-222222222222"
DUE_FUNCTION = ("select prosrc, proowner::regrole::text, prosecdef from pg_proc "
                "where oid = 'app.automation_due_tenants()'::regprocedure")
SNAPSHOT = (
    "select (select count(*) from pg_policies where schemaname = 'public'), "
    "(select count(*) from information_schema.role_table_grants where table_schema = 'public'), "
    "(select count(*) from pg_class where relnamespace = 'public'::regnamespace and relrowsecurity), "
    "(select count(*) from pg_class where relnamespace = 'public'::regnamespace and relforcerowsecurity), "
    "(select count(*) from pg_class where relnamespace = 'public'::regnamespace and relkind = 'r'), "
    "(select count(*) from pg_proc where pronamespace in ('public'::regnamespace, 'app'::regnamespace))")


# (name, is it a partial unique index?) of the broadcast recipient key, constraint or index.
BROADCAST_KEY = (
    "select i.relname, ix.indpred is not null from pg_index ix join pg_class i on i.oid = ix.indexrelid "
    "where ix.indrelid = 'public.broadcast_recipients'::regclass and i.relname = 'broadcast_recipients_once'")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0064PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0064-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0064-dirs-"))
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
        db = f"m64_c{type(self)._n:02d}"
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

    def _exists(self, db: str, table: str) -> bool:
        return self._q(db, "select to_regclass(%s) is not null", (f"public.{table}",))[0][0]

    def _as_backend(self, db: str, tenant: str | None, sql: str, params=()):
        """Run one statement as the real application role, scoped to one tenant."""
        with self.cluster.connect(BOOTSTRAP, db) as c:
            try:
                c.execute("set local role app_backend")
                if tenant:
                    c.execute("select set_config('app.tenant_id', %s, true)", (tenant,))
                cur = c.execute(sql, params or None)
                return [tuple(r) for r in cur.fetchall()] if cur.description else cur.rowcount
            finally:
                c.rollback()

    def _customer(self, db: str, tenant: str, wa_id: str) -> str:
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            return str(c.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) "
                                 "returning id", (tenant, wa_id)).fetchone()[0])

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_creates_the_tables_with_forced_rls_and_least_privilege(self):
        db = self._fresh_db()
        for table in TABLES:
            self.assertFalse(self._exists(db, table))
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        for table in TABLES:
            self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class "
                                         "where oid = %s::regclass", (f"public.{table}",)), [(True, True)])
            self.assertEqual(self._q(db, "select policyname, roles::text, cmd from pg_policies "
                                         "where tablename = %s", (table,)),
                             [(f"{table}_backend_all", "{app_backend}", "ALL")])
            self.assertEqual(self._q(
                db, "select count(*) from information_schema.role_table_grants where table_name = %s "
                    "and grantee in ('public', 'anon', 'authenticated', 'service_role')", (table,)), [(0,)])
        grants = {t: sorted(p for (p,) in self._q(
            db, "select privilege_type from information_schema.role_table_grants where table_name = %s "
                "and grantee = 'app_backend'", (t,))) for t in TABLES}
        self.assertEqual(grants, {"customer_identity_aliases": ["INSERT", "SELECT", "UPDATE"],
                                  "customer_identity_merges": ["INSERT", "SELECT"]})
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))

    def test_c03_additive_no_backfill_and_nothing_else_changes(self):
        db = self._fresh_db()
        customer = self._customer(db, TENANT_A, "254700000051")
        before = (self._q(db, SNAPSHOT), self._q(db, DUE_FUNCTION))
        self.assertIsNone(self._install(db)[0])
        for table in TABLES:
            self.assertEqual(self._q(db, f"select count(*) from public.{table}"), [(0,)], "no backfill")
        self.assertEqual(self._q(db, "select id::text from public.customers where wa_id = '254700000051'"),
                         [(customer,)])
        after = self._q(db, SNAPSHOT)[0]
        b = before[0][0]
        # exactly the two new tables, their two policies and their grants; nothing else moved
        self.assertEqual((after[0] - b[0], after[2] - b[2], after[3] - b[3], after[4] - b[4],
                          after[5] - b[5]), (2, 2, 2, 2, 0))
        self.assertEqual(self._q(db, DUE_FUNCTION), before[1])  # no function replaced: no 0057 wrapper
        self.assertEqual(self._q(db, BROADCAST_KEY), [("broadcast_recipients_once", True)])
        self.assertEqual(self._q(db, "select count(*) from information_schema.columns where table_name = "
                                     "'broadcast_recipients' and column_name = 'merged_from_customer_id' "
                                     "and is_nullable = 'YES'"), [(1,)])

    def test_c03b_the_relaxed_broadcast_key_still_refuses_ordinary_duplicates(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        customer = self._customer(db, TENANT_A, "254700000051")
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.whatsapp_templates (tenant_id, channel_id, name, language, "
                      "category, body_text, variables, status, meta_template_id, meta_status, content_hash, "
                      "approved_hash, approved_at) select %s, id, 'k', 'en', 'UTILITY', 'Hi', '[]'::jsonb, "
                      "'approved', '9', 'APPROVED', repeat('a', 64), repeat('a', 64), now() "
                      "from public.tenant_channels where tenant_id = %s limit 1", (TENANT_A, TENANT_A))
            c.execute("insert into public.broadcasts (tenant_id, channel_id, template_id, name, category) "
                      "select %s, channel_id, id, 'k', 'UTILITY' from public.whatsapp_templates "
                      "where tenant_id = %s and name = 'k'", (TENANT_A, TENANT_A))
            broadcast = c.execute("select id from public.broadcasts where tenant_id = %s",
                                  (TENANT_A,)).fetchone()[0]
            row = ("insert into public.broadcast_recipients (tenant_id, broadcast_id, customer_id, status, "
                   "skip_reason, merged_from_customer_id) values (%s, %s, %s, 'skipped', 'x', %s)")
            c.execute(row, (TENANT_A, broadcast, customer, None))
            with self.assertRaises(psycopg.errors.UniqueViolation):
                c.execute(row, (TENANT_A, broadcast, customer, None))
            # a marked row may repeat the pair, but only for a recorded merge of this tenant
            other = c.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                              (TENANT_A, "254700000052")).fetchone()[0]
            c.execute("insert into public.customer_identity_merges (tenant_id, kept_customer_id, "
                      "merged_customer_id, kept_key_masked, merged_key_masked) values (%s, %s, %s, 'k', 'm')",
                      (TENANT_A, customer, other))
            c.execute(row, (TENANT_A, broadcast, customer, other))

    def _marked_row_fixture(self, db: str):
        """A tenant-A broadcast, its kept customer with an ordinary row, and a merged-away customer."""
        kept = self._customer(db, TENANT_A, "254700000061")
        gone = self._customer(db, TENANT_A, "254700000062")
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("insert into public.whatsapp_templates (tenant_id, channel_id, name, language, "
                      "category, body_text, variables, status, meta_template_id, meta_status, content_hash, "
                      "approved_hash, approved_at) select %s, id, 'm', 'en', 'UTILITY', 'Hi', '[]'::jsonb, "
                      "'approved', '9', 'APPROVED', repeat('a', 64), repeat('a', 64), now() "
                      "from public.tenant_channels where tenant_id = %s limit 1", (TENANT_A, TENANT_A))
            c.execute("insert into public.broadcasts (tenant_id, channel_id, template_id, name, category) "
                      "select %s, channel_id, id, 'm', 'UTILITY' from public.whatsapp_templates "
                      "where tenant_id = %s and name = 'm'", (TENANT_A, TENANT_A))
            broadcast = c.execute("select id from public.broadcasts where tenant_id = %s and name = 'm'",
                                  (TENANT_A,)).fetchone()[0]
            c.execute("insert into public.broadcast_recipients (tenant_id, broadcast_id, customer_id, status, "
                      "skip_reason) values (%s, %s, %s, 'skipped', 'x')", (TENANT_A, broadcast, kept))
        return broadcast, kept, gone

    def test_c03c_a_marked_broadcast_row_needs_a_recorded_merge_and_is_never_sendable(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        broadcast, kept, gone = self._marked_row_fixture(db)
        marked = ("insert into public.broadcast_recipients (tenant_id, broadcast_id, customer_id, status, "
                  "skip_reason, merged_from_customer_id) values (%s, %s, %s, %s, %s, %s)")
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            # 1. no merge recorded for that customer: refused at commit (deferred FK)
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                c.execute(marked, (TENANT_A, broadcast, kept, "skipped", "x", gone))
            # 2. a merge recorded in ANOTHER tenant does not count
            other_tenant_customer = c.execute(
                "insert into public.customers (tenant_id, wa_id) values (%s, '254700000063') returning id",
                (TENANT_B,)).fetchone()[0]
            c.execute("insert into public.customer_identity_merges (tenant_id, kept_customer_id, "
                      "merged_customer_id, kept_key_masked, merged_key_masked) "
                      "select %s, %s, %s, 'k', 'm'", (TENANT_B, other_tenant_customer, gone))
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                c.execute(marked, (TENANT_A, broadcast, kept, "skipped", "x", gone))
            c.execute("insert into public.customer_identity_merges (tenant_id, kept_customer_id, "
                      "merged_customer_id, kept_key_masked, merged_key_masked) values (%s, %s, %s, 'k', 'm')",
                      (TENANT_A, kept, gone))
            # 3. a marked row can never be queued (so the sender never claims it)
            with self.assertRaises(psycopg.errors.CheckViolation):
                c.execute(marked, (TENANT_A, broadcast, kept, "queued", None, gone))
            # 4. it cannot name the customer it belongs to
            with self.assertRaises(psycopg.errors.CheckViolation):
                c.execute(marked, (TENANT_A, broadcast, kept, "skipped", "x", kept))
            # 5. with a recorded merge of this tenant it is accepted, and it cannot be re-queued later
            row_id = c.execute(marked + " returning id", (TENANT_A, broadcast, kept, "skipped", "x", gone)).fetchone()[0]
            with self.assertRaises(psycopg.errors.CheckViolation):
                c.execute("update public.broadcast_recipients set status = 'queued', skip_reason = null "
                          "where id = %s", (row_id,))
            # 6. an ordinary (unmarked) duplicate is still refused
            with self.assertRaises(psycopg.errors.UniqueViolation):
                c.execute(marked, (TENANT_A, broadcast, kept, "skipped", "x", None))
        # 7. inside one transaction the audit may come after the marked row (as the merge does)
        db2 = self._fresh_db()
        self.assertIsNone(self._install(db2)[0])
        broadcast2, kept2, gone2 = self._marked_row_fixture(db2)
        with self.cluster.connect(BOOTSTRAP, db2) as c:
            c.execute(marked, (TENANT_A, broadcast2, kept2, "skipped", "x", gone2))
            c.execute("insert into public.customer_identity_merges (tenant_id, kept_customer_id, "
                      "merged_customer_id, kept_key_masked, merged_key_masked) values (%s, %s, %s, 'k', 'm')",
                      (TENANT_A, kept2, gone2))
            c.commit()
        self.assertEqual(self._q(db2, "select count(*) from public.broadcast_recipients "
                                      "where merged_from_customer_id is not null"), [(1,)])

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        before = self._q(db, SNAPSHOT)
        err, _, ran = self._install(db, _inject("comment on table public.customer_identity_aliases is"
                                                "\n  'Every phone number / BSUID that resolves to one "
                                                "customer of one tenant. Linked only from Meta webhook "
                                                "data.';"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertEqual(self._q(db, SNAPSHOT), before)
        for table in TABLES:
            self.assertFalse(self._exists(db, table))
        self.assertEqual(self._q(db, "select count(*) from public.saas_schema_migrations where version = %s",
                                 (NAME,)), [(0,)])

    def test_c05_behaviour_as_the_application_role_under_rls(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        a1 = self._customer(db, TENANT_A, "254700000051")
        a2 = self._customer(db, TENANT_A, "KE.TestUser51")
        b1 = self._customer(db, TENANT_B, "254700000051")
        insert = ("insert into public.customer_identity_aliases (tenant_id, customer_id, alias_kind, "
                  "alias, source) values (%s, %s, %s, %s, 'meta_link')")
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("set local role app_backend")
            c.execute("select set_config('app.tenant_id', %s, true)", (TENANT_A,))
            c.execute(insert, (TENANT_A, a1, "phone", "254700000051"))
            c.execute(insert, (TENANT_A, a2, "bsuid", "KE.TestUser51"))
            c.execute("savepoint s")
            with self.assertRaises(psycopg.errors.UniqueViolation):          # one alias, one customer
                c.execute(insert, (TENANT_A, a2, "phone", "254700000051"))
            c.execute("rollback to savepoint s")
            for kind, alias in (("phone", "12"), ("phone", "+254700000051"), ("bsuid", "us.abc"),
                                ("bsuid", "254700000051"), ("email", "a@b.co")):
                with self.assertRaises(psycopg.errors.CheckViolation, msg=(kind, alias)):
                    c.execute(insert, (TENANT_A, a1, kind, alias))
                c.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):      # customer of another tenant
                c.execute(insert, (TENANT_A, b1, "phone", "254700000052"))
            c.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                c.execute("delete from public.customer_identity_aliases")
            c.rollback()
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("set local role app_backend")
            c.execute("select set_config('app.tenant_id', %s, true)", (TENANT_B,))
            c.execute(insert, (TENANT_B, b1, "phone", "254700000051"))       # same alias, other tenant: fine
            self.assertEqual(c.execute("select count(*) from public.customer_identity_aliases").fetchone()[0], 1)
            c.rollback()
        # the audit: once per merged customer, insert-only
        merge = ("insert into public.customer_identity_merges (tenant_id, kept_customer_id, "
                 "merged_customer_id, kept_key_masked, merged_key_masked) values (%s, %s, %s, 'a', 'b')")
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("set local role app_backend")
            c.execute("select set_config('app.tenant_id', %s, true)", (TENANT_A,))
            c.execute(merge, (TENANT_A, a1, a2))
            c.execute("savepoint s")
            with self.assertRaises(psycopg.errors.UniqueViolation):
                c.execute(merge, (TENANT_A, a1, a2))
            c.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.CheckViolation):
                c.execute(merge, (TENANT_A, a1, a1))
            c.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                c.execute("update public.customer_identity_merges set moved = '{}'::jsonb")
            c.rollback()
        # tenant B cannot see tenant A's rows
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute(insert, (TENANT_A, a1, "phone", "254700000051"))
        self.assertEqual(self._as_backend(db, TENANT_B, "select count(*) from public.customer_identity_aliases"),
                         [(0,)])
        self.assertEqual(self._as_backend(db, TENANT_A, "select count(*) from public.customer_identity_aliases"),
                         [(1,)])
        self.assertEqual(self._as_backend(db, None, "select count(*) from public.customer_identity_aliases"),
                         [(0,)])

    def test_c06_the_documented_rollback_restores_the_previous_catalogue(self):
        db = self._fresh_db()
        before = self._q(db, SNAPSHOT)
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute("alter table public.broadcast_recipients "
                      "drop constraint broadcast_recipients_merged_from_merge_fk")
            c.execute("drop table public.customer_identity_merges")
            c.execute("drop table public.customer_identity_aliases")
            c.execute("drop index public.broadcast_recipients_once")
            c.execute("alter table public.broadcast_recipients drop column merged_from_customer_id")
            c.execute("alter table public.broadcast_recipients "
                      "add constraint broadcast_recipients_once unique (broadcast_id, customer_id)")
        self.assertEqual(self._q(db, SNAPSHOT), before)
        self.assertEqual(self._q(db, BROADCAST_KEY), [("broadcast_recipients_once", False)])


class Migration0064PathPg16Tests(_Migration0064PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0064PathPg17Tests(_Migration0064PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0064PathPg18Tests(_Migration0064PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
