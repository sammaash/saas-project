"""Migration 0065 (conversation message marks) on the production (Supabase) role model, through the
REAL runner.

A throwaway cluster (``tests/pg_role_emulation.py``) with a NON-superuser ``postgres`` operator is
migrated 0001-0064 + local + seed by the real runner; every case works on a fresh copy and applies 0065.

  C01 clean apply as the non-superuser: the backfill gives every conversation that has messages its
      exact newest inbound/outbound times (two tenants), the table is RLS enabled AND forced with the
      tenant policy, app_backend holds select/insert/update only and no exposed role holds anything,
      the three triggers exist (all deferred), the function is SECURITY INVOKER with a pinned
      search_path and no PUBLIC execute; the ledger records the checksum
  C02 re-application is a runner no-op
  C03 additive: no existing message or conversation row, policy, grant or function changes
  C04 a failure injected after the table is created rolls everything back
  C05 behaviour as the application role under RLS: a mark appears when the writing transaction
      commits (not before), only for the tenant of that transaction; another tenant neither sees nor
      can forge it; the backend cannot delete marks; a rolled-back message leaves no mark
  C06 exact recompute on update / delete, removal with the conversation, and the documented rollback
      removes every object while message inserts keep working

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
NAME = "0065_conversation_message_marks.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m65_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0065 FAILURE'; end $inj$;"
TABLE = "public.conversation_message_marks"
TRIGGERS = ("messages_marks_on_delete", "messages_marks_on_insert", "messages_marks_on_update")
FUNCTIONS = ("track_conversation_message_marks",)
ROLLBACK = (
    "drop trigger messages_marks_on_insert on public.messages",
    "drop trigger messages_marks_on_update on public.messages",
    "drop trigger messages_marks_on_delete on public.messages",
    "drop function app.track_conversation_message_marks()",
    "drop table public.conversation_message_marks",
)
MARKS = ("select conversation_id::text, "
         "(extract(epoch from last_inbound_at - timestamptz '2026-01-01') / 60)::int, "
         "(extract(epoch from last_outbound_at - timestamptz '2026-01-01') / 60)::int "
         f"from {TABLE} order by 1")
EXPECTED_FROM_MESSAGES = (
    "select conversation_id::text, "
    "(extract(epoch from max(received_at) filter (where direction = 'inbound') "
    "  - timestamptz '2026-01-01') / 60)::int, "
    "(extract(epoch from max(received_at) filter (where direction = 'outbound') "
    "  - timestamptz '2026-01-01') / 60)::int "
    "from public.messages group by 1 order by 1")
#: The invariant documented in the 0065 header (the same test as its self-check): a conversation with
#: messages has an exact mark; any other row has both marks NULL.
INVARIANT_VIOLATIONS = (
    "select count(*) from (select m.tenant_id, m.conversation_id, "
    "max(m.received_at) filter (where m.direction = 'inbound') as i, "
    "max(m.received_at) filter (where m.direction = 'outbound') as o "
    "from public.messages m group by 1, 2) x "
    "full join public.conversation_message_marks k "
    "on k.tenant_id = x.tenant_id and k.conversation_id = x.conversation_id "
    "where (x.conversation_id is null and (k.last_inbound_at is not null or k.last_outbound_at is not null)) "
    "or (x.conversation_id is not null and (k.conversation_id is null "
    "or k.last_inbound_at is distinct from x.i or k.last_outbound_at is distinct from x.o))")
#: How the application reads a marks row (customers.py): the waiting predicate and the inbox sort
#: key. For a NULL/NULL row: not waiting, and the sort key is the one a missing row gives.
READS_LIKE_MISSING = (
    "select coalesce(k.last_inbound_at > coalesce(k.last_outbound_at, '-infinity'::timestamptz), false), "
    "greatest(c.last_message_at, k.last_inbound_at, k.last_outbound_at, c.created_at) "
    "  is not distinct from greatest(c.last_message_at, c.created_at) "
    "from public.conversations c join public.conversation_message_marks k "
    "on k.conversation_id = c.id and k.tenant_id = c.tenant_id where c.id = %s")
OTHER_FUNCTIONS = ("select p.proname, md5(p.prosrc), p.prosecdef, p.proowner::regrole::text "
                   "from pg_proc p where p.pronamespace = 'app'::regnamespace "
                   "and p.proname <> all(%s) order by 1, 2")
OTHER_POLICIES = ("select tablename, policyname, cmd, roles::text, qual, with_check from pg_policies "
                  "where schemaname = 'public' and tablename <> 'conversation_message_marks' order by 1, 2")
OTHER_GRANTS = ("select table_name, grantee, privilege_type from information_schema.role_table_grants "
                "where table_schema = 'public' and table_name <> 'conversation_message_marks' order by 1, 2, 3")


def _inject(after: str) -> str:
    assert TEXT.count(after) == 1, (after, TEXT.count(after))
    i = TEXT.index(after) + len(after)
    return TEXT[:i] + "\n" + INJECTED + "\n" + TEXT[i:]


class _Migration0065PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0065-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0065-dirs-"))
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
        db = f"m65_c{type(self)._n:02d}"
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
        """(tenant, channel) for the two seeded tenants, in a stable order."""
        rows = self._q(db, "select t.id::text, (select c.id::text from public.tenant_channels c "
                           "where c.tenant_id = t.id order by c.id limit 1) from public.tenants t "
                           "order by t.id")
        rows = [r for r in rows if r[1] is not None]
        self.assertGreaterEqual(len(rows), 2)
        return rows[:2]

    def _conversation(self, db: str, tenant: str, channel: str, label: str) -> str:
        """A fictional customer and conversation inserted straight into the copy (bootstrap role)."""
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            customer = c.execute(
                "insert into public.customers (tenant_id, wa_id, name) values (%s, %s, 'Marks Test') "
                "returning id", (tenant, f"2547000650{label}")).fetchone()[0]
            return str(c.execute(
                "insert into public.conversations (tenant_id, customer_id, channel_id, status) "
                "values (%s, %s, %s, 'open') returning id", (tenant, customer, channel)).fetchone()[0])

    @staticmethod
    def _insert_sql() -> str:
        return ("insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, message_type, body_text, received_at) values (%s, %s, %s, %s, %s, 'text', "
                "'fake', timestamptz '2026-01-01' + %s * interval '1 minute')")

    def _message(self, db: str, tenant: str, channel: str, conversation: str, direction: str,
                 minute: int) -> None:
        sender = "customer" if direction == "inbound" else "staff"
        with self.cluster.connect(BOOTSTRAP, db) as c:   # committed on exit
            c.execute(self._insert_sql(), (tenant, channel, conversation, direction, sender, minute))

    def _backend(self, db: str, tenant: str | None):
        """A connection acting as the application role for ``tenant`` (one transaction)."""
        c = self.cluster.connect(BOOTSTRAP, db)
        c.execute("set local role app_backend")
        if tenant:
            c.execute("select set_config('app.tenant_id', %s, true)", (tenant,))
        return c

    def _fixture(self, db: str):
        (t1, ch1), (t2, ch2) = self._tenants(db)
        a = self._conversation(db, t1, ch1, "01")
        b = self._conversation(db, t1, ch1, "02")
        c = self._conversation(db, t2, ch2, "03")
        empty = self._conversation(db, t2, ch2, "04")
        for conversation, tenant, channel, direction, minute in (
                (a, t1, ch1, "inbound", 1), (a, t1, ch1, "outbound", 2), (a, t1, ch1, "inbound", 3),
                (b, t1, ch1, "outbound", 5),
                (c, t2, ch2, "inbound", 7), (c, t2, ch2, "outbound", 7)):
            self._message(db, tenant, channel, conversation, direction, minute)
        return (t1, ch1), (t2, ch2), a, b, c, empty

    # ------------------------------------------------------------------ cases
    def test_c01_clean_apply_backfills_exactly_and_is_locked_down(self):
        db = self._fresh_db()
        _, _, a, b, c, empty = self._fixture(db)
        self.assertFalse(self._exists(db))
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        marks = {row[0]: row[1:] for row in self._q(db, MARKS)}
        self.assertEqual(marks[a], (3, 2))
        self.assertEqual(marks[b], (None, 5))
        self.assertEqual(marks[c], (7, 7))
        self.assertNotIn(empty, marks)
        self.assertEqual(self._q(db, MARKS), self._q(db, EXPECTED_FROM_MESSAGES))
        self.assertEqual(self._q(db, "select relrowsecurity, relforcerowsecurity from pg_class "
                                     "where oid = %s::regclass", (TABLE,)), [(True, True)])
        self.assertEqual(
            self._q(db, "select policyname, cmd, roles::text, qual, with_check from pg_policies "
                        "where schemaname = 'public' and tablename = 'conversation_message_marks'"),
            [("conversation_message_marks_backend_all", "ALL", "{app_backend}",
              "(tenant_id = app.current_tenant_id())", "(tenant_id = app.current_tenant_id())")])
        grants = self._q(db, "select grantee, privilege_type from information_schema.role_table_grants "
                             "where table_schema = 'public' and table_name = 'conversation_message_marks' "
                             "and grantee <> %s order by 1, 2", (OPERATOR,))
        self.assertEqual([g for g in grants if g[0] == "app_backend"],
                         [("app_backend", "INSERT"), ("app_backend", "SELECT"), ("app_backend", "UPDATE")])
        self.assertEqual([g for g in grants if g[0] in ("PUBLIC", "public", "anon", "authenticated",
                                                        "service_role")], [])
        triggers = self._q(db, "select tgname, tgdeferrable, tginitdeferred from pg_trigger "
                               "where tgrelid = 'public.messages'::regclass and tgname like 'messages_marks_%%' "
                               "order by 1")
        self.assertEqual([t[0] for t in triggers], list(TRIGGERS))
        self.assertEqual([t[1:] for t in triggers], [(True, True)] * 3)   # all deferred to commit
        functions = self._q(
            db, "select p.proname, p.prosecdef, p.proconfig::text, "
                "exists (select 1 from aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x "
                "        where x.grantee = 0 and x.privilege_type = 'EXECUTE'), "
                "has_function_privilege('anon', p.oid, 'execute'), "
                "has_function_privilege('authenticated', p.oid, 'execute') "
                "from pg_proc p where p.pronamespace = 'app'::regnamespace and p.proname = any(%s) "
                "order by 1", (list(FUNCTIONS),))
        self.assertEqual(functions, [(name, False, '{"search_path=pg_catalog, pg_temp"}', False, False, False)
                                     for name in FUNCTIONS])
        self.assertEqual(dict(self._q(db, "select version, checksum from public.saas_schema_migrations "
                                          "where version = %s", (NAME,))), {NAME: runner._checksum(TEXT)})

    def test_c02_reapplication_is_a_noop(self):
        db = self._fresh_db()
        self._fixture(db)
        self.assertIsNone(self._install(db)[0])
        before = self._q(db, MARKS)
        err, _, ran = self._install(db)
        self.assertEqual((err, ran), (None, []))
        self.assertEqual(self._q(db, MARKS), before)

    def test_c03_additive_nothing_existing_changes(self):
        db = self._fresh_db()
        self._fixture(db)
        rows = ("select (select md5(string_agg(m::text, '|' order by id)) from public.messages m), "
                "(select md5(string_agg(c::text, '|' order by id)) from public.conversations c), "
                "(select count(*) from public.customers)")
        snapshot = lambda: (self._q(db, rows), self._q(db, OTHER_POLICIES), self._q(db, OTHER_GRANTS),  # noqa: E731
                            self._q(db, OTHER_FUNCTIONS, (list(FUNCTIONS),)))
        before = snapshot()
        self.assertIsNone(self._install(db)[0])
        self.assertEqual(snapshot(), before)

    def test_c04_failure_rolls_everything_back(self):
        db = self._fresh_db()
        self._fixture(db)
        err, _, ran = self._install(db, _inject("alter table public.conversation_message_marks force row level security;"))
        self.assertIn("INJECTED", err)
        self.assertEqual(ran, [])
        self.assertFalse(self._exists(db))
        self.assertEqual(self._q(db, "select count(*) from pg_trigger where tgname like 'messages_marks_%%'"),
                         [(0,)])
        self.assertEqual(self._q(db, "select count(*) from pg_proc where pronamespace = 'app'::regnamespace "
                                     "and proname = any(%s)", (list(FUNCTIONS),)), [(0,)])
        self.assertEqual(self._q(db, "select count(*) from public.saas_schema_migrations where version = %s",
                                 (NAME,)), [(0,)])

    def test_c05_behaviour_as_the_application_role_under_rls(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        (t1, ch1), (t2, _ch2), a, b, _c, _empty = self._fixture(db)
        self.assertIsNone(self._install(db)[0])
        new = self._conversation(db, t1, ch1, "05")
        mark = f"select count(*) from {TABLE} where conversation_id = %s"

        conn = self._backend(db, t1)
        conn.execute(self._insert_sql(), (t1, ch1, new, "inbound", "customer", 11))
        self.assertEqual(conn.execute(mark, (new,)).fetchone()[0], 0)       # not before commit
        conn.commit()
        conn.close()
        self.assertEqual({r[0]: r[1:] for r in self._q(db, MARKS)}[new], (11, None))

        with self._backend(db, t1) as conn:                                    # own tenant: visible
            self.assertEqual(conn.execute(mark, (new,)).fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "select has_table_privilege(%s, 'delete'), has_table_privilege(%s, 'truncate')",
                (TABLE, TABLE)).fetchone(), (False, False))
            conn.rollback()
        with self._backend(db, t2) as conn:                                    # other tenant: invisible
            self.assertEqual(conn.execute(mark, (new,)).fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):      # ...and cannot forge one
                conn.execute(f"insert into {TABLE} (tenant_id, conversation_id, last_inbound_at) "
                             "values (%s, %s, now())", (t1, b))
            conn.rollback()
        with self._backend(db, None) as conn:                                  # no context: nothing
            self.assertEqual(conn.execute(f"select count(*) from {TABLE}").fetchone()[0], 0)
            conn.rollback()

        before = self._q(db, MARKS)
        conn = self._backend(db, t1)                                           # rolled back: no mark
        conn.execute(self._insert_sql(), (t1, ch1, a, "inbound", "customer", 99))
        conn.rollback()
        conn.close()
        self.assertEqual(self._q(db, MARKS), before)

    def test_c06_recompute_and_the_documented_rollback(self):
        db = self._fresh_db()
        (t1, ch1), _t2, a, b, _c, _empty = self._fixture(db)
        self.assertIsNone(self._install(db)[0])
        marks = lambda: {r[0]: r[1:] for r in self._q(db, MARKS)}  # noqa: E731
        with self.cluster.connect(BOOTSTRAP, db) as c:   # newest inbound of a moves to b
            c.execute("update public.messages set conversation_id = %s where conversation_id = %s "
                      "and direction = 'inbound' and received_at = timestamptz '2026-01-01' + interval '3 minutes'",
                      (b, a))
        self.assertEqual((marks()[a], marks()[b]), ((1, 2), (3, 5)))
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("delete from public.messages where conversation_id = %s and direction = 'outbound'", (b,))
        self.assertEqual(marks()[b], (3, None))
        self.assertEqual([r for r in self._q(db, MARKS) if r[1:] != (None, None)],
                         self._q(db, EXPECTED_FROM_MESSAGES))
        self.assertEqual(self._q(db, INVARIANT_VIOLATIONS), [(0,)])

        # Every message of b gone: the documented NULL/NULL row stays (app_backend has no DELETE on
        # the marks), it satisfies the invariant, and it reads exactly like a missing row.
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("delete from public.messages where conversation_id = %s", (b,))
        self.assertEqual(marks()[b], (None, None))
        self.assertEqual(self._q(db, INVARIANT_VIOLATIONS), [(0,)])
        self.assertEqual(self._q(db, READS_LIKE_MISSING, (b,)), [(False, True)])
        # The pre-0065 waiting test agrees: b has nothing waiting.
        self.assertEqual(self._q(db, "select exists (select 1 from public.messages where conversation_id = %s)",
                                 (b,)), [(False,)])
        # A new message brings the marks back exactly.
        self._message(db, t1, ch1, b, "inbound", 7)
        self.assertEqual(marks()[b], (7, None))
        self.assertEqual(self._q(db, INVARIANT_VIOLATIONS), [(0,)])
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("delete from public.messages where conversation_id = %s", (b,))
        self.assertEqual(marks()[b], (None, None))
        with self.cluster.connect(BOOTSTRAP, db) as c:
            c.execute("delete from public.conversations where id = %s", (a,))
        self.assertNotIn(a, marks())

        with self.cluster.connect(OPERATOR, db) as c:    # the ROLLBACK NOTE, as the operator
            for statement in ROLLBACK:
                c.execute(statement)
        self.assertFalse(self._exists(db))
        self.assertEqual(self._q(db, "select count(*) from pg_trigger where tgname like 'messages_marks_%%'"),
                         [(0,)])
        self.assertEqual(self._q(db, "select count(*) from pg_proc where pronamespace = 'app'::regnamespace "
                                     "and proname = any(%s)", (list(FUNCTIONS),)), [(0,)])
        self._message(db, t1, ch1, b, "inbound", 42)    # messages still work without the marks
        # b's earlier messages were all deleted above, so it holds only this new one.
        self.assertEqual(self._q(db, "select count(*) from public.messages where conversation_id = %s", (b,)),
                         [(1,)])


class Migration0065PathPg16Tests(_Migration0065PathTests, unittest.TestCase):
    MAJOR = 16


class Migration0065PathPg17Tests(_Migration0065PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0065PathPg18Tests(_Migration0065PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
