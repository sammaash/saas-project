"""Migration 0050 on the production (Supabase) role model, through the REAL migration runner.

Same construction as ``test_migration_0049_path.py``. Each class starts its own throwaway cluster
(``tests/pg_role_emulation.py``): bootstrap superuser ``supabase_admin`` and a NON-superuser,
BYPASSRLS ``postgres`` operator, as production. A template database is migrated 0001-0049 + local +
seed by the real runner as the operator. Every case works on a fresh copy. Fault-injected and
mutated variants are generated copies; the real file is never modified.

  P01 (G39) clean apply by the non-superuser runner; checksum recorded; the 5 guard triggers exist
  P02 (G39) no rewrite of the four guarded tables; existing intents are unchanged
  P03 (G39) failure injected after the pre-checks, after each guard trigger and at the very end:
      full rollback, covered state identical
  P04 (G39) re-application is a runner no-op; direct re-execution is idempotent (no duplicate objects)
  P05 (G39) lock profile and apply time with 1,000,000 messages (written to
      $S6_0050_EVIDENCE/lock_profile_pg<major>.json when set)
  P06 the superuser runner path also applies
  P07 (G32 a-d, F50-10, D50-1) fail-closed pre-checks: counter above the registry, a registry gap,
      a claim behind a non-terminal intent, two claims, and registry rows without a counter row each
      abort the migration with full rollback
  P08 (D50-R2-2) P-RLS: a narrowing (restrictive) or non-tenant policy that applies to app_backend
      aborts the migration
  P09 a runner that cannot bypass RLS is refused (its pre-checks could not see every row)
  P10 (G38) privilege drift (EXECUTE on a guard function, or app_backend DELETE) is refused
  P11 (G16) mutation probe: H2.2 implemented as "seq = counter + 1" refuses every compliant
      allocation; the real migration accepts it
  P12 on the production role model: app_backend allocates through the real helper, a jump-ahead
      counter update is refused (G19), and a direct claim of a non-head intent is refused (G28)

Run:
    python -m pytest tests/test_migration_0050_path.py -v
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
NAME = "0050_dispatch_fifo_head_and_counter_guards.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m50_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0050 FAILURE'; end $inj$;"
GUARD_TRIGGERS = {
    ("public.messages", "messages_dispatch_head_guard"),
    ("public.quotation_deliveries", "quotation_deliveries_dispatch_head_guard"),
    ("public.dispatch_allocations", "dispatch_allocations_counter_guard"),
    ("public.conversation_dispatch", "conversation_dispatch_step_guard"),
    ("public.conversation_dispatch", "conversation_dispatch_consumed_at_commit"),
}
TABLES = ("messages", "quotation_deliveries", "dispatch_allocations", "conversation_dispatch")


def _inject(after: str, text: str = TEXT, injected: str = INJECTED) -> str:
    assert text.count(after) == 1, (after, text.count(after))
    i = text.index(after) + len(after)
    return text[:i] + "\n" + injected + "\n" + text[i:]


def _diff(a: dict, b: dict) -> dict:
    return {k: {"before": a[k], "after": b[k]} for k in a if a[k] != b[k]}


class _Migration0050PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0050-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0050-dirs-"))
        cls.addClassCleanup(shutil.rmtree, cls.workdir, ignore_errors=True)
        cls._n = 0
        with cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {TEMPLATE} owner {OPERATOR}")
        with cls.cluster.connect(OPERATOR, TEMPLATE) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                runner.apply_migrations(c, cls._dir(None, include_0050=False))
                c.execute("select set_config('saas.allow_dev_data', 'on', false)")  # as run_migrations.main()
                runner.apply_all(c, REPO / "db" / "local", "local")
                runner.apply_all(c, REPO / "db" / "seeds", "seed")
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        # Pre-0050 compliant intents (allocated through the real helper before the guards exist).
        from saas import dispatch_intents  # noqa: PLC0415

        with cls.cluster.connect(BOOTSTRAP, TEMPLATE) as c:
            cur = c.cursor()
            tenant, channel = cur.execute(
                "select tenant_id, id from public.tenant_channels order by id limit 1").fetchone()
            conv = cls._conversation(cur, tenant, channel)
            for i in range(3):
                dispatch_intents.allocate_message(cur, tenant_id=str(tenant), channel_id=str(channel),
                                                  conversation_id=conv, body_text=f"pre-0050 {i}",
                                                  send_policy="any_mode")
            c.commit()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _conversation(cur, tenant, channel) -> str:
        customer = cur.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                               (tenant, "2547" + uuid.uuid4().hex[:8])).fetchone()[0]
        return str(cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id)"
                               " values (%s, %s, %s) returning id", (tenant, customer, channel)).fetchone()[0])

    @classmethod
    def _dir(cls, text: str | None, include_0050: bool = True) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < NAME:
                shutil.copyfile(p, d / p.name)
        if include_0050:
            (d / NAME).write_text(text if text is not None else TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m50_c{type(self)._n:02d}"
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")
            c.execute(f"create database {db} template {TEMPLATE} owner {OPERATOR}")
        self.addCleanup(self._drop_db, db)
        return db

    def _drop_db(self, db: str) -> None:
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")

    def _install(self, db: str, text: str | None = None, user: str = OPERATOR):
        """Apply 0001-0049 + the given 0050 text exactly as run_migrations.main() does."""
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
                "triggers": q("select (select n.nspname || '.' || k.relname from pg_class k join pg_namespace n"
                              " on n.oid = k.relnamespace where k.oid = tgrelid), tgname, tgenabled, tgdeferrable,"
                              " tginitdeferred"
                              " from pg_trigger where not tgisinternal and tgrelid in ('public.messages'::regclass,"
                              " 'public.quotation_deliveries'::regclass, 'public.dispatch_allocations'::regclass,"
                              " 'public.conversation_dispatch'::regclass) order by 1, 2"),
                "ledger": q("select version, checksum from public.saas_schema_migrations order by version"),
                "intents": q("select id, dispatch_seq, dispatch_state from public.messages"
                             " where dispatch_seq is not null order by id"),
                "registry": q("select tenant_id, conversation_id, dispatch_seq from public.dispatch_allocations"
                              " order by 1, 2, 3"),
                "counters": q("select tenant_id, conversation_id, next_dispatch_seq from public.conversation_dispatch"
                              " order by 1, 2"),
                "column_comments": q("select col_description('public.conversation_dispatch'::regclass, attnum)"
                                     " from pg_attribute where attrelid = 'public.conversation_dispatch'::regclass"
                                     " and attname = 'next_dispatch_seq'"),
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
                "roles": q("select rolname, rolbypassrls from pg_roles order by 1"),
            }

    def _assert_rolled_back(self, text: str, marker: str = "INJECTED", db: str | None = None,
                            user: str = OPERATOR) -> None:
        db = db or self._fresh_db()
        before = self._snapshot(db)
        err, state, ran = self._install(db, text, user=user)
        after = self._snapshot(db)
        self.assertIsNotNone(err)
        self.assertIn(marker, err)
        self.assertEqual(ran, [])
        self.assertEqual(_diff(before, after), {})
        self.assertFalse({(t, n) for t, n, *_ in after["triggers"]} & GUARD_TRIGGERS)
        self.assertNotIn(NAME, [v for v, _ in after["ledger"]])

    def _tenant_channel(self, c):
        return c.execute("select tenant_id, id from public.tenant_channels order by id limit 1").fetchone()

    # ------------------------------------------------------------------ cases
    def test_p01_clean_apply_by_the_non_superuser_runner(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        snap = self._snapshot(db)
        recorded = dict(snap["ledger"])[NAME]
        self.assertEqual(recorded, runner._checksum(TEXT))
        self.assertTrue(hashlib.sha256(TEXT.encode("utf-8")).hexdigest().startswith(recorded))
        triggers = {(t, n): (en, dfr, ini) for t, n, en, dfr, ini in snap["triggers"]}
        for key in GUARD_TRIGGERS:
            self.assertIn(key, triggers)
            self.assertEqual(triggers[key][0], "O")
        self.assertEqual(triggers[("public.conversation_dispatch", "conversation_dispatch_consumed_at_commit")][1:],
                         (True, True))

    def test_p02_no_rewrite_and_existing_intents_unchanged(self):
        db = self._fresh_db()
        nodes_sql = "select " + ", ".join(f"pg_relation_filenode('public.{t}')" for t in TABLES)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            nodes = c.execute(nodes_sql).fetchone()
        before = self._snapshot(db)
        self.assertIsNone(self._install(db)[0])
        after = self._snapshot(db)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute(nodes_sql).fetchone(), nodes)
        for key in ("intents", "registry", "counters"):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(len(after["intents"]), 3)

    def test_p03_failure_injection_rolls_back_completely(self):
        anchors = {
            "after_prechecks": "no tenant-keyed app_backend SELECT policy on ' || bad;\n  end if;\nend\n$$;",
            "after_messages_head": "before update of dispatch_state on public.messages\n"
                                   "  for each row when (new.dispatch_state is distinct from old.dispatch_state)\n"
                                   "  execute function app.enforce_dispatch_head();",
            "after_deliveries_head": "before update of dispatch_state on public.quotation_deliveries\n"
                                     "  for each row when (new.dispatch_state is distinct from old.dispatch_state)\n"
                                     "  execute function app.enforce_dispatch_head();",
            "after_allocation_guard": "for each row execute function app.enforce_dispatch_allocation();",
            "after_step_guard": "for each row execute function app.enforce_dispatch_counter_step();",
            "after_consumed_guard": "for each row execute function app.enforce_dispatch_counter_consumed();",
        }
        for label, anchor in anchors.items():
            with self.subTest(point=label):
                self._assert_rolled_back(_inject(anchor))
        with self.subTest(point="very_end"):
            self._assert_rolled_back(TEXT.rstrip("\n") + "\n" + INJECTED + "\n")

    def test_p04_reapplication_is_a_noop_and_direct_reexecution_is_idempotent(self):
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

    def test_p05_lock_profile_and_apply_time_with_a_million_messages(self):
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
                    " and k.relname = any(%s) order by 1, 2", (list(TABLES),)).fetchall()
            finally:
                c.rollback()
                if granted:
                    runner.release_provisioner_access(c)
        modes = {(r, m) for r, m in locks}
        for t in TABLES:
            self.assertIn((t, "ShareRowExclusiveLock"), modes)
            self.assertNotIn((t, "AccessExclusiveLock"), modes)
        profile = {"server_major": self.MAJOR, "messages_rows": count, "apply_seconds": round(elapsed, 3),
                   "locks": sorted(f"{r}:{m}" for r, m in modes)}
        out = os.environ.get("S6_0050_EVIDENCE")
        if out:
            Path(out).mkdir(parents=True, exist_ok=True)
            (Path(out) / f"lock_profile_pg{self.MAJOR}.json").write_text(json.dumps(profile, indent=2) + "\n",
                                                                         encoding="utf-8", newline="\n")
        print(f"\n0050 lock profile: {profile}")

    def test_p06_superuser_runner_path_also_applies(self):
        db = self._fresh_db()
        err, state, ran = self._install(db, user=BOOTSTRAP)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])

    # ---- P07: inconsistent pre-existing data (created as the superuser with triggers and FKs
    # bypassed, simulating a state that the 0046 guards should never have allowed)
    def _corrupt(self, db: str, build) -> None:
        with self.cluster.connect(BOOTSTRAP, db) as c:
            cur = c.cursor()
            cur.execute("set local session_replication_role = replica")
            tenant, channel = self._tenant_channel(cur)
            conv = self._conversation(cur, tenant, channel)

            def dlv(seq, state):
                """An unregistered delivery claimed for upload (corrupt: registry PK would refuse it)."""
                quote = cur.execute(
                    "insert into public.quotations (tenant_id, quotation_number, customer_name, issue_date,"
                    " expiry_date, currency, subtotal, total, tax_treatment) values (%s, %s, 'T', current_date,"
                    " current_date + 7, 'KES', 1, 1, 'none') returning id",
                    (tenant, "Q-" + uuid.uuid4().hex[:8])).fetchone()[0]
                cur.execute(
                    "insert into public.quotation_deliveries (tenant_id, quotation_id, channel_id, conversation_id,"
                    " customer_wa_id, idempotency_key, dispatch_seq, dispatch_state, send_policy, sender_type,"
                    " claim_token, claim_generation, claim_expires_at, dispatched_at)"
                    " values (%s, %s, %s, %s, '254700000000', %s, %s, %s, 'any_mode', 'assistant',"
                    "         gen_random_uuid(), 1, clock_timestamp() + interval '1 minute', clock_timestamp())",
                    (tenant, quote, channel, conv, uuid.uuid4().hex, seq, state))

            def msg(seq, state="pending", register=True):
                claimed = state == "dispatched"
                mid = cur.execute(
                    "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                    " body_text, dispatch_seq, dispatch_state, send_policy, claim_token, claim_generation,"
                    " claim_expires_at, dispatched_at, uncertain_stage)"
                    " values (%s, %s, %s, 'outbound', 'assistant', 'x', %s, %s, 'any_mode',"
                    "         case when %s then gen_random_uuid() end, case when %s then 1 else 0 end,"
                    "         case when %s then clock_timestamp() + interval '1 minute' end,"
                    "         case when %s then clock_timestamp() end,"
                    "         case when %s = 'uncertain' then 'send' end) returning id",
                    (tenant, channel, conv, seq, state, claimed, claimed, claimed, claimed,
                     state)).fetchone()[0]
                if register:
                    cur.execute("insert into public.dispatch_allocations (tenant_id, conversation_id, dispatch_seq,"
                                " source_kind, message_id) values (%s, %s, %s, 'message', %s)",
                                (tenant, conv, seq, mid))
                return mid

            def counter(value):
                cur.execute("insert into public.conversation_dispatch (tenant_id, conversation_id, next_dispatch_seq)"
                            " values (%s, %s, %s)", (tenant, conv, value))

            build(msg, counter, dlv)
            c.commit()

    def test_p07_prechecks_abort_on_inconsistent_data(self):
        cases = {
            "e_two_claims_same_seq": (lambda msg, counter, dlv: (msg(1, "dispatched"), counter(1),
                                                                 dlv(1, "upload_dispatched")),
                                      "out-of-order or concurrent claims"),
            "a_counter_above_registry": (lambda msg, counter, *_: (msg(1), counter(3)),
                                         "counter differs from the last registered sequence"),
            "a2_counter_without_registry": (lambda msg, counter, *_: counter(2),
                                            "counter differs from the last registered sequence"),
            "b_registry_gap": (lambda msg, counter, *_: (msg(1), msg(3), counter(3)),
                               "registry sequences are not contiguous"),
            "c_claim_behind_pending": (lambda msg, counter, *_: (msg(1), msg(2, "dispatched"), counter(2)),
                                       "out-of-order or concurrent claims"),
            "c2_claim_behind_uncertain": (lambda msg, counter, *_: (msg(1, "uncertain"), msg(2, "dispatched"),
                                                                counter(2)),
                                          "out-of-order or concurrent claims"),
            "d_registry_without_counter": (lambda msg, counter, *_: msg(1),
                                           "registry rows without a counter row"),
        }
        for label, (build, marker) in cases.items():
            with self.subTest(case=label):
                db = self._fresh_db()
                self._corrupt(db, build)
                self._assert_rolled_back(TEXT, "0050 pre-check: " + marker, db=db)

    def test_p08_p_rls_narrowing_policy_aborts(self):
        cases = {
            "restrictive_on_messages": "create policy narrow_m on public.messages as restrictive for select"
                                       " to app_backend using (direction = 'outbound')",
            "extra_permissive_to_public": "create policy wide_q on public.quotation_deliveries for select"
                                          " to public using (true)",
            "restrictive_on_registry": "create policy narrow_r on public.dispatch_allocations as restrictive"
                                       " for all to app_backend using (dispatch_seq < 100)",
        }
        for label, ddl in cases.items():
            with self.subTest(case=label):
                db = self._fresh_db()
                with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
                    c.execute(ddl)
                self._assert_rolled_back(TEXT, "0050 pre-check (P-RLS)", db=db)
        with self.subTest(case="missing_select_policy"):
            db = self._fresh_db()
            with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
                c.execute("drop policy messages_backend_select on public.messages")
                c.execute("drop policy messages_backend_all on public.messages")
            self._assert_rolled_back(TEXT, "no tenant-keyed app_backend SELECT policy", db=db)

    def test_p09_runner_without_rls_bypass_is_refused(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"alter role {OPERATOR} nobypassrls")
        try:
            before = self._snapshot(db)
            err, _, ran = self._install(db)
            after = self._snapshot(db)
        finally:
            with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
                c.execute(f"alter role {OPERATOR} bypassrls")
        self.assertIsNotNone(err)
        self.assertIn("must bypass RLS", err)
        self.assertEqual(ran, [])
        before.pop("roles"), after.pop("roles")
        self.assertEqual(_diff(before, after), {})

    def test_p10_privilege_drift_is_refused_by_the_fail_closed_check(self):
        anchor = "revoke execute on function app.enforce_dispatch_counter_consumed() from public;"
        for label, injected, marker in (
                ("head_fn_backend", "grant execute on function app.enforce_dispatch_head() to app_backend;",
                 "0050 EPA-O1"),
                ("allocation_fn_public", "grant execute on function app.enforce_dispatch_allocation() to public;",
                 "0050 EPA-O1"),
                ("consumed_fn_anon", "grant execute on function app.enforce_dispatch_counter_consumed() to anon;",
                 "0050 EPA-O1"),
                ("registry_update", "grant update on public.dispatch_allocations to app_backend;", "0050: app_backend"),
                ("counter_delete", "grant delete on public.conversation_dispatch to app_backend;", "0050: app_backend"),
                ("counter_update_revoked", "revoke update on public.conversation_dispatch from app_backend;",
                 "0050: app_backend")):
            with self.subTest(drift=label):
                self._assert_rolled_back(_inject(anchor, injected=injected), marker)

    def _allocate(self, db: str, conv: str | None = None):
        """Allocate one message through the real helper as app_backend; return (error, seq)."""
        import psycopg  # noqa: PLC0415
        from saas import dispatch_intents  # noqa: PLC0415

        with self.cluster.connect(BOOTSTRAP, db) as c:
            cur = c.cursor()
            tenant, channel = self._tenant_channel(cur)
            conv = conv or self._conversation(cur, tenant, channel)
            c.commit()
            cur.execute("set role app_backend")
            cur.execute("select set_config('app.tenant_id', %s, false)", (str(tenant),))
            try:
                mid = dispatch_intents.allocate_message(cur, tenant_id=str(tenant), channel_id=str(channel),
                                                        conversation_id=conv, body_text="probe",
                                                        send_policy="any_mode")
                c.commit()
            except psycopg.Error as e:
                c.rollback()
                return e, None, conv
            seq = cur.execute("select dispatch_seq from public.messages where id = %s", (mid,)).fetchone()[0]
            c.commit()
            return None, seq, conv

    def test_p11_off_by_one_mutation_is_caught(self):
        mutated = TEXT.replace("  if new.dispatch_seq is distinct from v_counter then",
                               "  if new.dispatch_seq is distinct from v_counter + 1 then")
        self.assertNotEqual(mutated, TEXT)
        db = self._fresh_db()
        self.assertIsNone(self._install(db, mutated)[0])
        err, seq, _ = self._allocate(db)
        self.assertIsNotNone(err, "the off-by-one mutant accepted a compliant allocation")
        self.assertEqual(err.sqlstate, "23514")
        self.assertIn("dispatch_allocation: H2.2", err.diag.message_primary)

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        err, seq, conv = self._allocate(db)
        self.assertIsNone(err, err)
        self.assertEqual(seq, 1)
        err, seq, _ = self._allocate(db, conv)
        self.assertIsNone(err, err)
        self.assertEqual(seq, 2)

    def test_p12_backend_on_the_production_role_model(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        self.assertIsNone(self._allocate(db)[0])
        err, _, conv = self._allocate(db)
        self.assertIsNone(err)
        self.assertIsNone(self._allocate(db, conv)[0])  # seqs 1, 2 in conv
        with self.cluster.connect(BOOTSTRAP, db) as c:
            cur = c.cursor()
            tenant, _ = self._tenant_channel(cur)
            cur.execute("set role app_backend")
            cur.execute("select set_config('app.tenant_id', %s, false)", (str(tenant),))
            with self.assertRaises(psycopg.Error) as ctx:
                cur.execute("update public.conversation_dispatch set next_dispatch_seq = next_dispatch_seq + 5"
                            " where conversation_id = %s", (conv,))
            self.assertEqual(ctx.exception.sqlstate, "23514")
            self.assertIn("dispatch_allocation: H2.3", ctx.exception.diag.message_primary)
            c.rollback()
            cur.execute("set role app_backend")
            cur.execute("select set_config('app.tenant_id', %s, false)", (str(tenant),))
            with self.assertRaises(psycopg.Error) as ctx:
                cur.execute("update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(),"
                            " claim_generation = claim_generation + 1,"
                            " claim_expires_at = clock_timestamp() + interval '1 minute',"
                            " dispatched_at = clock_timestamp() where conversation_id = %s and dispatch_seq = 2",
                            (conv,))
            self.assertEqual(ctx.exception.sqlstate, "23514")
            self.assertIn("dispatch_head: H1.1", ctx.exception.diag.message_primary)
            c.rollback()


class Migration0050PathPg17Tests(_Migration0050PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0050PathPg18Tests(_Migration0050PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
