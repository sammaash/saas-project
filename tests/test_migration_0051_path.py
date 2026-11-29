"""Migration 0051 (BSM) on the production (Supabase) role model, through the REAL migration runner (B28).

Same construction as ``test_migration_0050_path.py``: each class starts its own throwaway cluster
(``tests/pg_role_emulation.py``) with bootstrap superuser ``supabase_admin`` and a NON-superuser,
BYPASSRLS ``postgres`` operator. A template database is migrated 0001-0050 + local + seed by the real
runner as the operator, then given pre-0051 intents (pending, and one suppressed by the pre-0051 J3).
Every case works on a fresh copy; fault-injected and mutated variants are generated copies.

  Q01 clean apply by the non-superuser runner; checksum recorded; guards, tables and validated
      constraints exist
  Q02 no rewrite of public.messages; existing intents (incl. a pre-0051 suppressed one) unchanged
  Q03 failure injected after the tables, after the columns, after the message guard, after the API
      and at the very end: full rollback, covered state identical
  Q04 re-application is a runner no-op; direct re-execution is idempotent
  Q05 lock profile and apply time with 1,000,000 messages ($S6_0051_EVIDENCE/lock_profile_pg<major>.json)
  Q06 the superuser runner path also applies
  Q07 (B30 mutation) EXECUTE drift on the API or a trigger function, or audit-table drift, aborts
  Q08 on the production role model: an owner previews and executes; staff, authenticated and anon are
      refused; J3 mode suppression (C-1 engine change) releases the head

Run:
    python -m pytest tests/test_migration_0051_path.py -v
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from db import run_migrations as runner  # noqa: E402  (the real migration runner)
from pg_role_emulation import BOOTSTRAP, OPERATOR, SupabaseRoleCluster  # noqa: E402

MIGRATIONS_DIR = REPO / "db" / "migrations"
NAME = "0051_owner_bulk_suppression.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m51_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0051 FAILURE'; end $inj$;"
NEW_TRIGGERS = {
    ("public.messages", "messages_suppression_guard"),
    ("public.dispatch_suppression_previews", "dispatch_suppression_previews_insert_guard"),
    ("public.dispatch_suppression_batches", "dispatch_suppression_batches_insert_guard"),
}
OTHER_TABLES = ("conversations", "quotation_deliveries", "dispatch_allocations", "conversation_dispatch",
                "tenants", "tenant_users")


def _inject(after: str, text: str = TEXT, injected: str = INJECTED) -> str:
    assert text.count(after) == 1, (after, text.count(after))
    i = text.index(after) + len(after)
    return text[:i] + "\n" + injected + "\n" + text[i:]


def _diff(a: dict, b: dict) -> dict:
    return {k: {"before": a[k], "after": b[k]} for k in a if a[k] != b[k]}


class _Migration0051PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0051-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0051-dirs-"))
        cls.addClassCleanup(shutil.rmtree, cls.workdir, ignore_errors=True)
        cls._n = 0
        with cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {TEMPLATE} owner {OPERATOR}")
        with cls.cluster.connect(OPERATOR, TEMPLATE) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                runner.apply_migrations(c, cls._dir(None, include_0051=False))
                c.execute("select set_config('saas.allow_dev_data', 'on', false)")  # as run_migrations.main()
                runner.apply_all(c, REPO / "db" / "local", "local")
                runner.apply_all(c, REPO / "db" / "seeds", "seed")
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        from saas import dispatch_intents  # noqa: PLC0415

        with cls.cluster.connect(BOOTSTRAP, TEMPLATE) as c:
            cur = c.cursor()
            tenant, channel = cls._tenant_channel(cur)
            conv = cls._conversation(cur, tenant, channel)
            mids = [dispatch_intents.allocate_message(cur, tenant_id=str(tenant), channel_id=str(channel),
                                                      conversation_id=conv, body_text=f"pre-0051 {i}",
                                                      send_policy="ai_active_only") for i in range(3)]
            c.commit()
            # The pre-0051 J3 suppression (no reason) of the head: must stay valid after 0051.
            cur.execute("update public.messages set dispatch_state = 'suppressed' where id = %s", (mids[0],))
            c.commit()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _tenant_channel(cur):
        return cur.execute("select tenant_id, id from public.tenant_channels order by id limit 1").fetchone()

    @staticmethod
    def _conversation(cur, tenant, channel) -> str:
        customer = cur.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                               (tenant, "2547" + uuid.uuid4().hex[:8])).fetchone()[0]
        return str(cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id)"
                               " values (%s, %s, %s) returning id", (tenant, customer, channel)).fetchone()[0])

    @classmethod
    def _dir(cls, text: str | None, include_0051: bool = True) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < NAME:
                shutil.copyfile(p, d / p.name)
        if include_0051:
            (d / NAME).write_text(text if text is not None else TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m51_c{type(self)._n:02d}"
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
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            def q(sql):
                return [tuple(r) for r in c.execute(sql).fetchall()]
            return {
                "triggers": q("select n.nspname || '.' || k.relname, t.tgname, t.tgenabled from pg_trigger t"
                              " join pg_class k on k.oid = t.tgrelid join pg_namespace n on n.oid = k.relnamespace"
                              " where not t.tgisinternal order by 1, 2"),
                "ledger": q("select version, checksum from public.saas_schema_migrations order by version"),
                "intents": q("select id, dispatch_seq, dispatch_state from public.messages"
                             " where dispatch_seq is not null order by id"),
                "message_columns": q("select attname from pg_attribute where attrelid = 'public.messages'::regclass"
                                     " and attnum > 0 and not attisdropped order by attnum"),
                "constraints": q("select conrelid::regclass::text, conname, convalidated from pg_constraint"
                                 " where connamespace = 'public'::regnamespace order by 1, 2"),
                "catalogue_relations": q("select n.nspname, c.relname, c.relkind, coalesce(c.relacl::text, ''),"
                                         " c.relrowsecurity, c.relforcerowsecurity from pg_class c"
                                         " join pg_namespace n on n.oid = c.relnamespace"
                                         " where n.nspname in ('public', 'app') order by 1, 2"),
                "catalogue_functions": q("select p.oid::regprocedure::text, pg_get_userbyid(p.proowner),"
                                         " coalesce(p.proacl::text, ''), md5(pg_get_functiondef(p.oid)) from pg_proc p"
                                         " join pg_namespace n on n.oid = p.pronamespace"
                                         " where n.nspname in ('public', 'app') and p.prokind in ('f', 'p') order by 1"),
                "all_policies": q("select polrelid::regclass::text, polname, polpermissive,"
                                  " pg_get_expr(polqual, polrelid), pg_get_expr(polwithcheck, polrelid)"
                                  " from pg_policy order by 1, 2"),
            }

    def _assert_rolled_back(self, text: str, marker: str = "INJECTED") -> None:
        db = self._fresh_db()
        before = self._snapshot(db)
        err, _, ran = self._install(db, text)
        after = self._snapshot(db)
        self.assertIsNotNone(err)
        self.assertIn(marker, err)
        self.assertEqual(ran, [])
        self.assertEqual(_diff(before, after), {})
        self.assertNotIn(("suppression_reason",), after["message_columns"])
        self.assertNotIn(NAME, [v for v, _ in after["ledger"]])

    # ------------------------------------------------------------------ cases
    def test_q01_clean_apply_by_the_non_superuser_runner(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        snap = self._snapshot(db)
        recorded = dict(snap["ledger"])[NAME]
        self.assertEqual(recorded, runner._checksum(TEXT))
        self.assertTrue(hashlib.sha256(TEXT.encode("utf-8")).hexdigest().startswith(recorded))
        triggers = {(t, n): en for t, n, en in snap["triggers"]}
        for key in NEW_TRIGGERS:
            self.assertEqual(triggers.get(key), "O", key)
        constraints = {n: v for t, n, v in snap["constraints"] if t.split(".")[-1] == "messages"}
        for name in ("messages_suppression_batch_fkey", "messages_suppression_reason_domain",
                     "messages_suppression_batch_pairing", "messages_suppression_state_pairing"):
            self.assertIs(constraints[name], True, name)

    def test_q02_no_rewrite_and_existing_intents_unchanged(self):
        db = self._fresh_db()
        node_sql = "select pg_relation_filenode('public.messages')"
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            node = c.execute(node_sql).fetchone()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        after = self._snapshot(db)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute(node_sql).fetchone(), node)
            self.assertEqual(c.execute("select count(*) from public.messages where dispatch_state = 'suppressed'"
                                       " and suppression_reason is null").fetchone()[0], 1)
        self.assertEqual(before["intents"], after["intents"])
        self.assertEqual(len(after["intents"]), 3)

    def test_q03_failure_injection_rolls_back_completely(self):
        anchors = {
            "after_tables": "constraint dispatch_suppression_batches_count_check check (expected_count between 1 and 1000)\n);",
            "after_columns": "alter table public.messages validate constraint messages_suppression_batch_fkey;",
            "after_message_guard": "for each row execute function app.enforce_message_suppression();",
            "after_api": "grant execute on function app.require_bulk_suppression_owner() to app_backend;",
        }
        for label, anchor in anchors.items():
            with self.subTest(point=label):
                self._assert_rolled_back(_inject(anchor))
        with self.subTest(point="very_end"):
            self._assert_rolled_back(TEXT.rstrip("\n") + "\n" + INJECTED + "\n")

    def test_q04_reapplication_is_a_noop_and_direct_reexecution_is_idempotent(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        s1 = self._snapshot(db)
        err, _, ran = self._install(db)
        self.assertIsNone(err)
        self.assertEqual(ran, [])
        self.assertEqual(_diff(s1, self._snapshot(db)), {})
        with self.cluster.connect(OPERATOR, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                psycopg.ClientCursor(c).execute(TEXT)
                c.commit()
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        self.assertEqual(_diff(s1, self._snapshot(db)), {})

    def test_q05_lock_profile_and_apply_time_with_a_million_messages(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            tenant, channel = self._tenant_channel(c)
            conv = self._conversation(c, tenant, channel)
            c.execute("insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                      " body_text) select %s, %s, %s, 'inbound', 'customer', 'synthetic ' || g"
                      " from generate_series(1, 1000000) g", (tenant, channel, conv))
            c.execute("analyze public.messages")
            count = c.execute("select count(*) from public.messages").fetchone()[0]
        with self.cluster.connect(OPERATOR, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                started = time.perf_counter()
                psycopg.ClientCursor(c).execute(TEXT)
                elapsed = time.perf_counter() - started
                locks = c.execute(
                    "select k.relname, l.mode from pg_locks l join pg_class k on k.oid = l.relation"
                    " where l.pid = pg_backend_pid() and l.granted and k.relnamespace = 'public'::regnamespace"
                    " and k.relkind = 'r' order by 1, 2").fetchall()
            finally:
                c.rollback()
                if granted:
                    runner.release_provisioner_access(c)
        modes = {(r, m) for r, m in locks}
        self.assertIn(("messages", "AccessExclusiveLock"), modes)
        for t in OTHER_TABLES:
            self.assertNotIn((t, "AccessExclusiveLock"), modes, t)
        profile = {"server_major": self.MAJOR, "messages_rows": count, "apply_seconds": round(elapsed, 3),
                   "locks": sorted(f"{r}:{m}" for r, m in modes)}
        out = os.environ.get("S6_0051_EVIDENCE")
        if out:
            Path(out).mkdir(parents=True, exist_ok=True)
            (Path(out) / f"lock_profile_pg{self.MAJOR}.json").write_text(json.dumps(profile, indent=2) + "\n",
                                                                         encoding="utf-8", newline="\n")
        print(f"\n0051 lock profile: {profile}")

    def test_q06_superuser_runner_path_also_applies(self):
        db = self._fresh_db()
        err, state, ran = self._install(db, user=BOOTSTRAP)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])

    def test_q07_privilege_drift_is_refused_by_the_fail_closed_check(self):
        anchor = "grant execute on function app.require_bulk_suppression_owner() to app_backend;"
        for label, injected, marker in (
                ("preview_authenticated",
                 "grant execute on function app.bulk_suppression_preview(uuid[], timestamptz) to authenticated;",
                 "0051: API function executable by an unexpected role"),
                ("execute_public",
                 "grant execute on function app.bulk_suppress_pending(uuid, text, text, text) to public;",
                 "0051: API function executable by an unexpected role"),
                ("guard_backend", "grant execute on function app.enforce_message_suppression() to app_backend;",
                 "0051 EPA-O1"),
                ("batch_update", "grant update on public.dispatch_suppression_batches to app_backend;",
                 "0051: app_backend privileges on the audit tables are too wide"),
                ("api_revoked",
                 "revoke execute on function app.bulk_suppress_pending(uuid, text, text, text) from app_backend;",
                 "0051: app_backend cannot execute the bulk suppression API")):
            with self.subTest(drift=label):
                self._assert_rolled_back(_inject(anchor, injected=injected), marker)

    def test_q08_owner_flow_and_refusals_on_the_production_role_model(self):
        import psycopg  # noqa: PLC0415

        from platform_admin.services import dispatch_engine  # noqa: PLC0415
        from saas import dispatch_intents  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        owner, staff = str(uuid.uuid4()), str(uuid.uuid4())
        with self.cluster.connect(BOOTSTRAP, db) as c:
            cur = c.cursor()
            tenant, channel = self._tenant_channel(cur)
            for user, role in ((owner, "owner"), (staff, "staff")):
                cur.execute("insert into public.tenant_users (tenant_id, user_id, role, status)"
                            " values (%s, %s, %s, 'active')", (tenant, user, role))
            conv = self._conversation(cur, tenant, channel)
            mode_conv = self._conversation(cur, tenant, channel)
            c.commit()
            cur.execute("set role app_backend")
            cur.execute("select set_config('app.tenant_id', %s, false)", (str(tenant),))
            replies = [dispatch_intents.allocate_message(cur, tenant_id=str(tenant), channel_id=str(channel),
                                                         conversation_id=conv, body_text=f"r{i}",
                                                         send_policy="ai_active_only") for i in range(2)]
            head = dispatch_intents.allocate_message(cur, tenant_id=str(tenant), channel_id=str(channel),
                                                     conversation_id=mode_conv, body_text="ai",
                                                     send_policy="ai_active_only")
            nxt = dispatch_intents.allocate_message(cur, tenant_id=str(tenant), channel_id=str(channel),
                                                    conversation_id=mode_conv, body_text="sys",
                                                    send_policy="any_mode")
            c.commit()

            def claims(user):
                cur.execute("set role app_backend")
                cur.execute("select set_config('app.tenant_id', %s, false)", (str(tenant),))
                cur.execute("select set_config('request.jwt.claims', %s, false)",
                            (json.dumps({"sub": user}) if user else "",))

            for role in ("authenticated", "anon"):
                with self.subTest(role=role):
                    cur.execute("reset role")
                    cur.execute(f"set role {role}")
                    with self.assertRaises(psycopg.Error) as ctx:
                        cur.execute("select * from app.bulk_suppression_preview(array[%s]::uuid[], null)", (conv,))
                    self.assertEqual(ctx.exception.sqlstate, "42501")
                    c.rollback()
            claims(staff)
            with self.assertRaises(psycopg.Error) as ctx:
                cur.execute("select * from app.bulk_suppression_preview(array[%s]::uuid[], null)", (conv,))
            self.assertEqual(ctx.exception.sqlstate, "42501")
            c.rollback()

            claims(owner)
            pid, count = cur.execute("select preview_id, candidate_count from"
                                     " app.bulk_suppression_preview(array[%s]::uuid[], null)", (conv,)).fetchone()
            c.commit()
            self.assertEqual(count, 2)
            claims(owner)
            batch = cur.execute("select app.bulk_suppress_pending(%s, 'SUPPRESS 2', 'q08', 'path test')",
                                (pid,)).fetchone()[0]
            c.commit()
            cur.execute("reset role")
            states = cur.execute("select dispatch_state, suppression_reason, suppression_batch_id from public.messages"
                                 " where id = any(%s::uuid[])", ([str(r) for r in replies],)).fetchall()
            self.assertEqual({tuple(s) for s in states}, {("suppressed", "owner_bulk", batch)})

            cur.execute("update public.conversations set ai_mode = 'human' where id = %s", (mode_conv,))
            c.commit()
            claims(None)
            claim = dispatch_engine.claim_head(cur, tenant_id=str(tenant), conversation_id=mode_conv, lease_s=30)
            c.commit()
            self.assertEqual(str(claim.source_id), str(nxt))
            cur.execute("reset role")
            self.assertEqual(tuple(cur.execute("select dispatch_state, suppression_reason from public.messages"
                                               " where id = %s", (head,)).fetchone()),
                             ("suppressed", "mode_ineligible"))


class Migration0051PathPg17Tests(_Migration0051PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0051PathPg18Tests(_Migration0051PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
