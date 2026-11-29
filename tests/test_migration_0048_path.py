"""Migration 0048 on the production (Supabase) role model, through the REAL migration runner.

S6-6 stage 6a (MIGRATION_0048_SCOPE.md items 1-4); OpenAI stage-6a review round 1 (finding 3:
"no true pre-migration L-pre row test"). Same construction as ``test_migration_0047_path.py``.

Each class starts its own throwaway cluster (``tests/pg_role_emulation.py``): bootstrap superuser
``supabase_admin`` and a NON-superuser ``postgres`` operator (CREATEROLE/CREATEDB/BYPASSRLS), as
production. A template database is migrated 0001-0047 + local + seed by the real runner as the
non-superuser operator, then pre-0048 webhook events in every live-release state are added
(class L-pre). Every case works on a fresh copy. After each case the database is dropped and the
census writer role removed (AO-5 recovery, OD-S2-H1), so every install starts from the production
precondition.

  P01 clean apply by the non-superuser runner; checksum recorded
  P02 L-pre rows keep accept_seq NULL and are otherwise unchanged; no table rewrite; rows inserted
      afterwards draw increasing values; every new constraint is validated
  P03 lock profile: the migration transaction holds AccessExclusiveLock on whatsapp_webhook_events
      from its first ALTER until commit (stage-6a review: the index builds add no new lock type but
      lengthen that window; the window is the whole transaction, measured at about 1.2 s for 1M
      rows locally, and bounded at apply time)
  P04 the superuser runner path (provisioning path P) applies, and the accept_seq sequence is owned
      by the table owner (stage-6a finding 6a-F2)
  P05 (stage 6b, LG4) a requeue waits for a transaction holding the per-key inbound lock, then
      re-checks with a fresh snapshot: a new-path event of the key committed meanwhile refuses it
  P05b (stage 6b, v11 Z15) concurrent requeue of two L-pre events of one key: neither succeeds
      (each is the other's U3(b) blocker; v11's "exactly one succeeds" is unreachable: finding 6b-F1)
  P06 (stage 6b, v12 G1) a token-less insert under REPEATABLE READ is refused
  P07 (stage 6b, v10 L1) renewal versus reclaim: the renewal waits for the row lock while the lease
      expires and the reclaim commits; exactly one succeeds
  P08 (stage 6b, v11 DG3) after the operator enables the gate, the live release's acceptance insert
      (claim_event, verbatim) is refused by I1 and writes nothing; a new-path insert (I2) is accepted
  P09-P12 (stage 6c, hardening SH3 = H3; proof cases SC1-H1, SC1-H1b, SC1-H2, SC1-H3) acting as the
      census writer, a replaced population body, a changed configuration or an added EXECUTE grant
      makes enablement fail (T11; CA3 when T11 is removed); gate stays NULL and the census empty
  P13 (stage 6c, SH2 = H2, SC-5 option A'; proof case SC5-5) a superuser runner binds the owner
      policy to the events table owner
  P14 (stage 6c, SH5 = H5) PUBLIC has no EXECUTE on the five trigger-only functions
  P15 (stage 6c review round 1, finding 1) the writer revokes EXECUTE from itself (an EMPTY ACL);
      enablement is refused, because SH3 requires the owner's own grant to exist

Run:
    python -m pytest tests/test_migration_0048_path.py -v
Set SAAS_REQUIRE_PG17_REGRESSION=1 / SAAS_REQUIRE_PG18_REGRESSION=1 to fail instead of skip when a
server version is not installed.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from db import run_migrations as runner  # noqa: E402  (the real migration runner)
from pg_role_emulation import BOOTSTRAP, OPERATOR, SupabaseRoleCluster, drop_census_writer  # noqa: E402

MIGRATIONS_DIR = REPO / "db" / "migrations"
NAME = "0048_inbound_worker_cutover.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m48_pre"
EVENTS = "public.whatsapp_webhook_events"
NEW_CONSTRAINTS = ("whatsapp_webhook_events_leased_processing", "whatsapp_webhook_events_accept_seq_required",
                   "whatsapp_webhook_events_legacy_resolution_domain", "whatsapp_webhook_events_legacy_resolution_pair")


class _Migration0048PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0048-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0048-dirs-"))
        cls.addClassCleanup(shutil.rmtree, cls.workdir, ignore_errors=True)
        cls._n = 0
        with cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {TEMPLATE} owner {OPERATOR}")
        with cls.cluster.connect(OPERATOR, TEMPLATE) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                runner.apply_migrations(c, cls._dir(include_0048=False))
                c.execute("select set_config('saas.allow_dev_data', 'on', false)")  # as run_migrations.main()
                runner.apply_all(c, REPO / "db" / "local", "local")
                runner.apply_all(c, REPO / "db" / "seeds", "seed")
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        # Pre-0048 webhook events (class L-pre) in every live-release state, inserted as the owner.
        with cls.cluster.connect(BOOTSTRAP, TEMPLATE, autocommit=True) as c:
            tenant, channel = c.execute("select tenant_id, id from public.tenant_channels order by id limit 1").fetchone()
            for i, st in enumerate(("processing", "processed", "failed", "ignored")):
                c.execute(
                    f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, status)"
                    " values (%s, %s, %s, %s, %s)", (tenant, channel, f"wamid.lpre.{i}", f"25470000{i:04d}", st))

    # ------------------------------------------------------------------ helpers
    @classmethod
    def _dir(cls, include_0048: bool = True) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < NAME:
                shutil.copyfile(p, d / p.name)
        if include_0048:
            (d / NAME).write_text(TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m48_c{type(self)._n:02d}"
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")
            drop_census_writer(c)  # AO-5: no pre-existing writer before an install
            c.execute(f"create database {db} template {TEMPLATE} owner {OPERATOR}")
        self.addCleanup(self._drop_db, db)
        return db

    def _drop_db(self, db: str) -> None:
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")
            drop_census_writer(c)

    def _install(self, db: str, user: str = OPERATOR):
        """Apply 0001-0047 + 0048 exactly as run_migrations.main() does."""
        import psycopg  # noqa: PLC0415

        d = self._dir()
        with self.cluster.connect(user, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                return None, None, runner.apply_migrations(c, d)
            except psycopg.Error as e:
                c.rollback()
                return (e.diag.message_primary or str(e)), e.sqlstate, []
            finally:
                if granted:
                    runner.release_provisioner_access(c)

    # ------------------------------------------------------------------ cases
    def test_p00_cluster_reproduces_the_production_role_model(self):
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            self.assertEqual(c.execute("select rolsuper from pg_roles where rolname = %s", (OPERATOR,)).fetchone()[0],
                             False)

    def test_p01_clean_apply_by_the_non_superuser_runner(self):
        import hashlib  # noqa: PLC0415

        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute("select checksum from public.saas_schema_migrations where version = %s",
                                       (NAME,)).fetchone()[0],
                             hashlib.sha256((MIGRATIONS_DIR / NAME).read_bytes()).hexdigest()[:16])

    def test_p02_l_pre_rows_keep_a_null_accept_seq_without_a_rewrite(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            node = c.execute(f"select pg_relation_filenode('{EVENTS}')").fetchone()[0]
            before = c.execute(f"select id, status, lease_generation, received_at from {EVENTS} order by id").fetchall()
        self.assertGreaterEqual(len(before), 4)
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute(f"select pg_relation_filenode('{EVENTS}')").fetchone()[0], node)
            self.assertEqual(c.execute(f"select id, status, lease_generation, received_at from {EVENTS}"
                                       " order by id").fetchall(), before)
            self.assertEqual(c.execute(f"select count(*) from {EVENTS} where accept_seq is not null"
                                       " or legacy_resolution is not null").fetchone()[0], 0)
            tenant, channel = c.execute("select tenant_id, id from public.tenant_channels order by id limit 1").fetchone()
            seqs = [c.execute(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key)"
                              " values (%s, %s, %s, '254799999999') returning accept_seq",
                              (tenant, channel, f"wamid.after.{i}")).fetchone()[0] for i in range(2)]
            self.assertIsNotNone(seqs[0])
            self.assertGreater(seqs[1], seqs[0])
            self.assertEqual(dict(c.execute(
                "select conname, convalidated from pg_constraint where conrelid = %s::regclass"
                " and conname = any(%s)", (EVENTS, list(NEW_CONSTRAINTS))).fetchall()),
                {n: True for n in NEW_CONSTRAINTS})

    def test_p03_lock_profile_holds_access_exclusive_on_events(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        with self.cluster.connect(OPERATOR, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                psycopg.ClientCursor(c).execute(TEXT)
                modes = [r[0] for r in c.execute(
                    "select l.mode from pg_locks l join pg_class k on k.oid = l.relation"
                    " where l.pid = pg_backend_pid() and l.granted and k.relname = 'whatsapp_webhook_events'"
                    " and k.relnamespace = 'public'::regnamespace").fetchall()]
            finally:
                c.rollback()
                if granted:
                    runner.release_provisioner_access(c)
        self.assertIn("AccessExclusiveLock", modes)

    def test_p04_superuser_runner_path_applies_and_the_sequence_has_the_table_owner(self):
        db = self._fresh_db()
        err, state, ran = self._install(db, user=BOOTSTRAP)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            owners = c.execute(
                "select pg_get_userbyid(s.relowner), pg_get_userbyid(t.relowner) from pg_class s, pg_class t"
                " where s.oid = 'public.whatsapp_webhook_events_accept_seq'::regclass and t.oid = %s::regclass",
                (EVENTS,)).fetchone()
        self.assertEqual(owners, (OPERATOR, OPERATOR))

    # ------------------------------------------------------------------ stage 6b (sessions)
    REQUEUE = (f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 1,"
               " lease_expires_at = clock_timestamp(), legacy_resolution = 'requeued',"
               " legacy_resolved_at = clock_timestamp(), legacy_resolved_by = app.current_user_id() where id = %s")
    KEY_LOCK = ("select pg_advisory_xact_lock(hashtextextended("
                "'inbound:' || %s || ':' || %s || ':' || %s, 0))")

    def _installed(self) -> tuple[str, str, str, str]:
        db = self._fresh_db()
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            tenant, channel = c.execute("select tenant_id, id from public.tenant_channels order by id limit 1").fetchone()
            owner = c.execute("select user_id from public.tenant_users where tenant_id = %s and role = 'owner'"
                              " and status = 'active' order by user_id limit 1", (tenant,)).fetchone()[0]
        return db, str(tenant), str(channel), str(owner)

    def _session(self, db, tenant, user=None):
        import json  # noqa: PLC0415

        c = self.cluster.connect(BOOTSTRAP, db)
        self.addCleanup(c.close)
        c.execute("set role app_backend")
        c.execute("select set_config('app.tenant_id', %s, false)", (tenant,))
        c.execute("select set_config('request.jwt.claims', %s, false)", (json.dumps({"sub": user}) if user else "",))
        c.commit()
        return c

    def _l_pre(self, db, tenant, channel, key, n):
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            return [c.execute(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, accept_seq)"
                              " values (%s, %s, %s, %s, null) returning id",
                              (tenant, channel, f"wamid.{key}.{i}", key)).fetchone()[0] for i in range(n)]

    def _waiting(self, db, pid) -> bool:
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            return c.execute("select exists (select 1 from pg_locks where pid = %s and not granted"
                             " and locktype = 'advisory')", (pid,)).fetchone()[0]

    @staticmethod
    def _in_thread(conn, sql, params, outcome):
        import psycopg  # noqa: PLC0415

        def run():
            try:
                outcome["rows"] = conn.execute(sql, params).rowcount
                conn.commit()
            except psycopg.Error as e:
                conn.rollback()
                outcome["error"] = (e.sqlstate, e.diag.message_primary)
        t = threading.Thread(target=run)
        t.start()
        return t

    def test_p05_requeue_waits_for_the_key_lock_and_rechecks(self):
        db, tenant, channel, owner = self._installed()
        key = "254722222222"
        (legacy,) = self._l_pre(db, tenant, channel, key, 1)
        worker = self._session(db, tenant)
        requeuer = self._session(db, tenant, owner)
        # A worker transaction holds the key lock (as acceptance and claim do, v10 sections 6.3/6.4)
        # and makes a new-path event of the key progress to business_committed.
        worker.execute(self.KEY_LOCK, (tenant, channel, key))
        event = worker.execute(
            f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, lease_token,"
            " lease_generation, lease_expires_at) values (%s, %s, 'wamid.p05.new', %s, gen_random_uuid(), 1,"
            " clock_timestamp()) returning id", (tenant, channel, key)).fetchone()[0]
        worker.execute(f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 2,"
                       " processing_attempts = 1, lease_expires_at = clock_timestamp() + interval '30 seconds'"
                       " where id = %s", (event,))
        worker.execute(f"update {EVENTS} set status = 'business_committed', lease_token = null,"
                       " lease_expires_at = null, lease_commit_token = lease_token,"
                       " business_committed_at = clock_timestamp(), business_committed_reason = 'normal',"
                       " outbound_intent_count = 0 where id = %s", (event,))
        outcome: dict = {}
        thread = self._in_thread(requeuer, self.REQUEUE, (legacy,), outcome)
        deadline = time.monotonic() + 10
        while not self._waiting(db, requeuer.info.backend_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        waited = self._waiting(db, requeuer.info.backend_pid)
        worker.commit()
        thread.join(10)
        self.assertTrue(waited, "the requeue did not wait for the key lock")
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome.get("error", (None,))[0], "23514", outcome)
        self.assertIn("U3: the key has another", outcome["error"][1])

    def test_p05b_concurrent_requeue_of_two_l_pre_events_admits_neither(self):
        db, tenant, channel, owner = self._installed()
        rows = self._l_pre(db, tenant, channel, "254733333333", 2)
        a, b = self._session(db, tenant, owner), self._session(db, tenant, owner)
        first: dict = {}
        second: dict = {}
        ta = self._in_thread(a, self.REQUEUE, (rows[0],), first)
        tb = self._in_thread(b, self.REQUEUE, (rows[1],), second)
        ta.join(10)
        tb.join(10)
        self.assertEqual((first.get("error", (None,))[0], second.get("error", (None,))[0]), ("23514", "23514"))
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute(f"select count(*) from {EVENTS} where legacy_resolution = 'requeued'")
                             .fetchone()[0], 0)

    def test_p06_token_less_insert_under_repeatable_read_is_refused(self):
        import psycopg  # noqa: PLC0415

        db, tenant, channel, _ = self._installed()
        c = self._session(db, tenant)
        c.execute("set transaction isolation level repeatable read")
        with self.assertRaises(psycopg.Error) as caught:
            c.execute(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key)"
                      " values (%s, %s, 'wamid.p06', '254744444444')", (tenant, channel))
        c.rollback()
        self.assertEqual(caught.exception.sqlstate, "23514")
        self.assertIn("READ COMMITTED", caught.exception.diag.message_primary)

    def test_p07_renewal_versus_reclaim_exactly_one_succeeds(self):
        db, tenant, channel, _ = self._installed()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            event = c.execute(
                f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, lease_token,"
                " lease_generation, lease_expires_at) values (%s, %s, 'wamid.p07', '254755555555',"
                " gen_random_uuid(), 1, clock_timestamp()) returning id", (tenant, channel)).fetchone()[0]
            token = c.execute(f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 2,"
                              " processing_attempts = 1, lease_expires_at = clock_timestamp() + interval '1 second'"
                              " where id = %s returning lease_token", (event,)).fetchone()[0]
        reclaimer, renewer = self._session(db, tenant), self._session(db, tenant)
        reclaimer.execute(f"select 1 from {EVENTS} where id = %s for update", (event,))
        renewal: dict = {}
        thread = self._in_thread(
            renewer, f"update {EVENTS} set lease_expires_at = clock_timestamp() + interval '30 seconds'"
                     " where id = %s and lease_token = %s and lease_expires_at > clock_timestamp()",
            (event, token), renewal)
        time.sleep(1.3)                                   # the lease expires while the renewal waits
        reclaimed = reclaimer.execute(
            f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 3, processing_attempts = 2,"
            " lease_expires_at = clock_timestamp() + interval '30 seconds'"
            " where id = %s and lease_token = %s and lease_expires_at <= clock_timestamp()", (event, token)).rowcount
        reclaimer.commit()
        thread.join(10)
        self.assertEqual(reclaimed, 1)
        self.assertEqual(renewal, {"rows": 0})            # the renewal's re-check no longer matches
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute(f"select lease_generation from {EVENTS} where id = %s", (event,)).fetchone()[0], 3)

    def test_p08_gate_enabled_refuses_the_live_release_insert(self):
        import psycopg  # noqa: PLC0415

        db, tenant, channel, _ = self._installed()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            # Age the template's legacy rows past the T6/T7 quiet windows (a U5 update that keeps the status).
            c.execute(f"update {EVENTS} set received_at = received_at - interval '1 hour'")
        with self.cluster.connect(OPERATOR, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                c.execute("select * from app.enable_inbound_worker('stage 6b P08 synthetic attestation')")
                c.commit()
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        old = self._session(db, tenant)
        with self.assertRaises(psycopg.Error) as caught:
            old.execute(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key)"
                        " values (app.current_tenant_id(), %s, %s, %s) on conflict (message_id) do nothing",
                        (channel, "wamid.p08.old", "254766666666"))
        old.rollback()
        self.assertEqual(caught.exception.sqlstate, "23514")
        self.assertIn("legacy acceptance closed", caught.exception.diag.message_primary)
        new = self._session(db, tenant)
        new.execute(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, lease_token,"
                    " lease_generation, lease_expires_at) values (app.current_tenant_id(), %s, 'wamid.p08.new',"
                    " '254766666666', gen_random_uuid(), 1, clock_timestamp())", (channel,))
        new.commit()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute(f"select array_agg(message_id order by message_id) from {EVENTS}"
                                       " where customer_key = '254766666666'").fetchone()[0], ["wamid.p08.new"])


    # ------------------------------------------------------------------ stage 6c (hardening SH2/SH3/SH5)
    WRITER = "saas_inbound_gate_census_writer"
    MALICIOUS_POPULATE = """create or replace function app.populate_inbound_gate_census() returns trigger
language plpgsql volatile security definer set search_path = pg_catalog, pg_temp as $fn$
begin
  -- tampered: writes ONE legacy row and skips the completeness checks
  insert into public.inbound_gate_legacy_census (event_id, enabled_xact_id)
  select e.id, pg_catalog.pg_current_xact_id() from public.whatsapp_webhook_events e
   where e.lease_generation = 0 order by e.id limit 1;
  return null;
end
$fn$"""

    def _as_writer(self, db, statements):
        """Act as the census writer (the SC-1 position) through the superuser, then restore the grants."""
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute(f"grant usage, create on schema app to {self.WRITER}")
            c.execute(f"set role {self.WRITER}")
            for sql in statements:
                c.execute(sql)
            c.execute("reset role")
            c.execute(f"revoke usage, create on schema app from {self.WRITER}")

    def _try_enable(self, db):
        import psycopg  # noqa: PLC0415

        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            c.execute(f"update {EVENTS} set received_at = received_at - interval '1 hour'")
        with self.cluster.connect(OPERATOR, db) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                c.execute("select * from app.enable_inbound_worker('stage 6c synthetic attestation')")
                c.commit()
                outcome = (None, None)
            except psycopg.Error as e:
                c.rollback()
                outcome = (e.sqlstate, e.diag.message_primary)
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            state = c.execute("select (select worker_enabled_at is null from public.inbound_worker_gate),"
                              " (select count(*) from public.inbound_gate_legacy_census)").fetchone()
        return outcome, state

    def test_p09_sh3_tampered_population_body_refuses_enablement(self):
        # Hardening SC1-H1: the body is replaced acting as the writer; T11 refuses, nothing commits.
        db, *_ = self._installed()
        self._as_writer(db, [self.MALICIOUS_POPULATE])
        (state, message), (gate_null, census_rows) = self._try_enable(db)
        self.assertEqual(state, "23514", message)
        self.assertIn("not installed as designed", message)
        self.assertEqual((gate_null, census_rows), (True, 0))

    def test_p10_sh3_census_check_refuses_when_t11_is_bypassed(self):
        # Hardening SC1-H1b: T11 removed from the gate guard; CA3 (independent check) still refuses.
        db, *_ = self._installed()
        self._as_writer(db, [self.MALICIOUS_POPULATE])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            body = c.execute("select pg_get_functiondef('app.enforce_inbound_worker_gate()'::regprocedure)").fetchone()[0]
            c.execute(body[:body.index("  -- T11")] + body[body.index("  -- T6 / T7"):])
        (state, message), (gate_null, census_rows) = self._try_enable(db)
        self.assertEqual(state, "23514", message)
        self.assertIn("binding is not as installed", message)
        self.assertEqual((gate_null, census_rows), (True, 0))

    def test_p11_sh3_changed_configuration_refuses_enablement(self):
        # Hardening SC1-H2: only the search_path setting of the population function changes.
        db, *_ = self._installed()
        self._as_writer(db, ["alter function app.populate_inbound_gate_census() set search_path = public, pg_catalog"])
        (state, message), (gate_null, census_rows) = self._try_enable(db)
        self.assertEqual(state, "23514", message)
        self.assertEqual((gate_null, census_rows), (True, 0))

    def test_p12_sh3_execute_granted_to_the_owner_refuses_enablement(self):
        # Hardening SC1-H3: the writer grants EXECUTE on its function; the ACL binding refuses.
        db, *_ = self._installed()
        self._as_writer(db, [f"grant execute on function app.populate_inbound_gate_census() to {OPERATOR}"])
        (state, message), (gate_null, census_rows) = self._try_enable(db)
        self.assertEqual(state, "23514", message)
        self.assertEqual((gate_null, census_rows), (True, 0))

    def test_p13_sh2_policy_is_bound_to_the_table_owner_even_for_a_superuser_runner(self):
        # Hardening SC5-5 / SC-5 option A': provisioning path P (superuser runner) binds the policy
        # to the events table owner, not to the role that applied the migration.
        db = self._fresh_db()
        err, state, _ = self._install(db, user=BOOTSTRAP)
        self.assertIsNone(err, (err, state))
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            roles, owner = c.execute(
                "select (select array_agg(pg_get_userbyid(r) order by 1) from pg_policy p, unnest(p.polroles) r"
                "        where p.polrelid = %s::regclass and p.polname = 'whatsapp_webhook_events_gate_check_select'),"
                " (select pg_get_userbyid(relowner) from pg_class where oid = %s::regclass)", (EVENTS, EVENTS)).fetchone()
        self.assertEqual((roles, owner), ([OPERATOR], OPERATOR))

    def test_p15_sh3_empty_population_acl_refuses_enablement(self):
        db, *_ = self._installed()
        self._as_writer(db, [f"revoke execute on function app.populate_inbound_gate_census() from {self.WRITER}"])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute("select proacl::text from pg_proc"
                                       " where oid = 'app.populate_inbound_gate_census()'::regprocedure").fetchone()[0], "{}")
        (state, message), (gate_null, census_rows) = self._try_enable(db)
        self.assertEqual(state, "23514", message)
        self.assertIn("not installed as designed", message)
        self.assertEqual((gate_null, census_rows), (True, 0))

    def test_p14_sh5_public_cannot_execute_the_trigger_only_functions(self):
        db, *_ = self._installed()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            rows = c.execute(
                "select p.proname, exists (select 1 from aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
                "                          where x.grantee = 0) from pg_proc p"
                " where p.pronamespace = 'app'::regnamespace and p.proname in ('enforce_webhook_event_lease_timing',"
                " 'enforce_inbound_worker_gate', 'reject_inbound_worker_gate_change',"
                " 'enforce_inbound_gate_census_insert', 'reject_inbound_gate_census_change') order by 1").fetchall()
        self.assertEqual(len(rows), 5)
        self.assertEqual([r for r in rows if r[1]], [])


class Migration0048PathPg17Tests(_Migration0048PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0048PathPg18Tests(_Migration0048PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
