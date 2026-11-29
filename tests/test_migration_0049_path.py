"""Migration 0049 on the production (Supabase) role model, through the REAL migration runner.

Same construction as ``test_migration_0047_path.py`` / ``test_migration_0048_path.py``. Each class
starts its own throwaway cluster (``tests/pg_role_emulation.py``): bootstrap superuser
``supabase_admin`` and a NON-superuser ``postgres`` operator, as production. A template database is
migrated 0001-0048 + local + seed by the real runner as the non-superuser operator, then legacy
handover rows with every pre-0049 reason and status are added. Every case works on a fresh copy.
Fault-injected variants are generated copies; the real file is never modified.

  N01 (MIG-49-1) clean apply by the non-superuser runner; checksum recorded
  N02 (MIG-49-4, -6) no rewrite of handover_requests or messages; legacy rows of every reason
      validate and are unchanged, with an empty ledger; every constraint is validated
  N03-N06 (MIG-49-2) failure injected after the reason domain, after the messages key, after the
      trigger, and at the very end: full rollback, covered state identical
  N07 (MIG-49-3) re-application is a runner no-op; direct re-execution is refused, state unchanged
  N08 (MIG-49-5) lock profile: the locks the migration transaction holds on messages and
      handover_requests, and the apply time with 1,000,000 messages (recorded for the production
      sizing preflight; written to $S6_0049_EVIDENCE/lock_profile_pg<major>.json when set)
  N09 the superuser runner path also applies
  N10 privilege drift (EXECUTE on the trigger function or the text function granted to a wrong role)
      is refused by the fail-closed check, with full rollback
  N11 (K9) on the production role model: the non-superuser owner cannot NULL the acknowledgement
      link by hand, erasing the message nulls only the link, and a second acknowledgement stays refused

Run:
    python -m pytest tests/test_migration_0049_path.py -v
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
NAME = "0049_fallback_acknowledgement_ledger.sql"
TEXT = (MIGRATIONS_DIR / NAME).read_text(encoding="utf-8")
TEMPLATE = "m49_pre"
INJECTED = "do $inj$ begin raise exception 'INJECTED 0049 FAILURE'; end $inj$;"
LEGACY_REASONS = ("unlisted_product", "unavailable_variant", "custom_order", "customer_request",
                  "quotation_request", "delivery_charge")
LEGACY_STATUSES = ("pending", "notified", "failed", "in_progress", "resolved", "pending")


def _inject(after: str, text: str = TEXT, injected: str = INJECTED) -> str:
    assert text.count(after) == 1, (after, text.count(after))
    i = text.index(after) + len(after)
    return text[:i] + "\n" + injected + "\n" + text[i:]


def _diff(a: dict, b: dict) -> dict:
    return {k: {"before": a[k], "after": b[k]} for k in a if a[k] != b[k]}


class _Migration0049PathTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0049-path")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls.workdir = Path(tempfile.mkdtemp(prefix="saas-0049-dirs-"))
        cls.addClassCleanup(shutil.rmtree, cls.workdir, ignore_errors=True)
        cls._n = 0
        with cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {TEMPLATE} owner {OPERATOR}")
        with cls.cluster.connect(OPERATOR, TEMPLATE) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                runner.apply_migrations(c, cls._dir(None, include_0049=False))
                c.execute("select set_config('saas.allow_dev_data', 'on', false)")  # as run_migrations.main()
                runner.apply_all(c, REPO / "db" / "local", "local")
                runner.apply_all(c, REPO / "db" / "seeds", "seed")
            finally:
                if granted:
                    runner.release_provisioner_access(c)
        # Pre-0049 handover rows: every reason of the 0045 domain, legacy statuses (inserted as the owner).
        with cls.cluster.connect(BOOTSTRAP, TEMPLATE, autocommit=True) as c:
            tenant = c.execute("select id from public.tenants order by id limit 1").fetchone()[0]
            for i, (reason, st) in enumerate(zip(LEGACY_REASONS, LEGACY_STATUSES)):
                c.execute(
                    "insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key,"
                    " dedupe_key, reason, status) values (%s, %s, 'Cake', %s, %s, %s, %s)",
                    (tenant, f"25471000{i:04d}", f"legacy-{i}", f"legacy49-dk-{i}", reason, st))

    # ------------------------------------------------------------------ helpers
    @classmethod
    def _dir(cls, text: str | None, include_0049: bool = True) -> Path:
        d = Path(tempfile.mkdtemp(dir=cls.workdir))
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if p.name < NAME:
                shutil.copyfile(p, d / p.name)
        if include_0049:
            (d / NAME).write_text(text if text is not None else TEXT, encoding="utf-8", newline="")
        return d

    def _fresh_db(self) -> str:
        type(self)._n += 1
        db = f"m49_c{type(self)._n:02d}"
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")
            c.execute(f"create database {db} template {TEMPLATE} owner {OPERATOR}")
        self.addCleanup(self._drop_db, db)
        return db

    def _drop_db(self, db: str) -> None:
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")

    def _install(self, db: str, text: str | None = None, user: str = OPERATOR):
        """Apply 0001-0048 + the given 0049 text exactly as run_migrations.main() does."""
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
        """The objects 0049 touches plus the whole public/app catalogue (compared by value)."""
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            def q(sql):
                return [tuple(r) for r in c.execute(sql).fetchall()]
            return {
                "handover_columns": q("select attname, format_type(atttypid, atttypmod), attnotnull from pg_attribute"
                                      " where attrelid = 'public.handover_requests'::regclass and attnum > 0"
                                      " and not attisdropped order by attnum"),
                "constraints": q("select conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated"
                                 " from pg_constraint where conrelid in ('public.handover_requests'::regclass,"
                                 " 'public.messages'::regclass) order by 1, 2"),
                "triggers": q("select tgrelid::regclass::text, tgname from pg_trigger where tgrelid in"
                              " ('public.handover_requests'::regclass, 'public.messages'::regclass)"
                              " and not tgisinternal order by 1, 2"),
                "indexes": q("select tablename, indexname from pg_indexes"
                             " where tablename in ('handover_requests', 'messages') order by 1, 2"),
                "ledger": q("select version, checksum from public.saas_schema_migrations order by version"),
                "handover_rows": q("select dedupe_key, reason, status from public.handover_requests order by dedupe_key"),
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
                "roles": q("select rolname from pg_roles order by 1"),
            }

    def _assert_rolled_back(self, text: str, marker: str = "INJECTED") -> None:
        db = self._fresh_db()
        before = self._snapshot(db)
        err, state, ran = self._install(db, text)
        after = self._snapshot(db)
        self.assertIsNotNone(err)
        self.assertIn(marker, err)
        self.assertEqual(ran, [])
        self.assertEqual(_diff(before, after), {})
        self.assertFalse(any(name == "handover_requests_fallback_ack_guard" for _, name in after["triggers"]))

    # ------------------------------------------------------------------ cases
    def test_n01_clean_apply_by_the_non_superuser_runner(self):
        db = self._fresh_db()
        err, state, ran = self._install(db)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            recorded = c.execute("select checksum from public.saas_schema_migrations where version = %s",
                                 (NAME,)).fetchone()
        self.assertIsNotNone(recorded)
        self.assertEqual(recorded[0], runner._checksum(TEXT))
        self.assertTrue(hashlib.sha256(TEXT.encode("utf-8")).hexdigest().startswith(recorded[0]))

    def test_n02_no_rewrite_and_legacy_rows_validate_unchanged(self):
        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            nodes = c.execute("select pg_relation_filenode('public.handover_requests'),"
                              " pg_relation_filenode('public.messages')").fetchone()
            rows = c.execute("select id, reason, status, updated_at from public.handover_requests order by id").fetchall()
        self.assertIsNone(self._install(db)[0])
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            self.assertEqual(c.execute("select pg_relation_filenode('public.handover_requests'),"
                                       " pg_relation_filenode('public.messages')").fetchone(), nodes)
            self.assertEqual(c.execute("select id, reason, status, updated_at from public.handover_requests"
                                       " order by id").fetchall(), rows)
            self.assertEqual(c.execute(
                "select count(*) from public.handover_requests where customer_ack_count <> 0 or fallback_event_count <> 0"
                " or last_customer_ack_at is not null or last_customer_ack_message_id is not null"
                " or last_fallback_at is not null").fetchone()[0], 0)
            self.assertEqual(c.execute(
                "select count(*) from pg_constraint where conrelid in ('public.handover_requests'::regclass,"
                " 'public.messages'::regclass) and not convalidated").fetchone()[0], 0)
        self.assertEqual({r[1] for r in rows} >= set(LEGACY_REASONS), True)

    def test_n03_failure_after_the_reason_domain_rolls_back(self):
        self._assert_rolled_back(_inject("  validate constraint handover_requests_reason_check;"))

    def test_n04_failure_after_the_messages_key_rolls_back(self):
        self._assert_rolled_back(_inject("  add constraint messages_id_tenant_key unique (id, tenant_id);"))

    def test_n05_failure_after_the_trigger_rolls_back(self):
        self._assert_rolled_back(_inject("  for each row execute function app.enforce_fallback_ack_ledger();"))

    def test_n06_failure_at_the_very_end_rolls_back(self):
        self._assert_rolled_back(TEXT.rstrip("\n") + "\n" + INJECTED + "\n")

    def test_n07_reapplication_is_a_noop_and_direct_reexecution_is_refused(self):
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

    def test_n08_lock_profile_and_apply_time_with_a_million_messages(self):
        import psycopg  # noqa: PLC0415

        db = self._fresh_db()
        with self.cluster.connect(BOOTSTRAP, db, autocommit=True) as c:
            tenant, channel = c.execute("select tenant_id, id from public.tenant_channels order by id limit 1").fetchone()
            customer = c.execute("insert into public.customers (tenant_id, wa_id) values (%s, '254799999999')"
                                 " returning id", (tenant,)).fetchone()[0]
            conv = c.execute("insert into public.conversations (tenant_id, customer_id, channel_id)"
                             " values (%s, %s, %s) returning id", (tenant, customer, channel)).fetchone()[0]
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
                    " and k.relname in ('messages', 'handover_requests') order by 1, 2").fetchall()
            finally:
                c.rollback()
                if granted:
                    runner.release_provisioner_access(c)
        modes = {(r, m) for r, m in locks}
        self.assertIn(("handover_requests", "AccessExclusiveLock"), modes)
        self.assertIn(("messages", "AccessExclusiveLock"), modes)
        profile = {"server_major": self.MAJOR, "messages_rows": count, "apply_seconds": round(elapsed, 3),
                   "locks": sorted(f"{r}:{m}" for r, m in modes)}
        out = os.environ.get("S6_0049_EVIDENCE")
        if out:
            Path(out).mkdir(parents=True, exist_ok=True)
            (Path(out) / f"lock_profile_pg{self.MAJOR}.json").write_text(json.dumps(profile, indent=2) + "\n",
                                                                         encoding="utf-8", newline="\n")
        print(f"\n0049 lock profile: {profile}")

    def test_n09_superuser_runner_path_also_applies(self):
        db = self._fresh_db()
        err, state, ran = self._install(db, user=BOOTSTRAP)
        self.assertIsNone(err, (err, state))
        self.assertEqual(ran, [NAME])

    def test_n10_privilege_drift_is_refused_by_the_fail_closed_check(self):
        anchor = "grant execute on function app.fallback_acknowledgement_text() to app_backend;"
        for label, injected, marker in (
                ("trigger_fn_backend", "grant execute on function app.enforce_fallback_ack_ledger() to app_backend;",
                 "0049 EPA-O1"),
                ("trigger_fn_public", "grant execute on function app.enforce_fallback_ack_ledger() to public;",
                 "0049 EPA-O1"),
                ("text_fn_anon", "grant execute on function app.fallback_acknowledgement_text() to anon;", "0049:"),
                ("text_fn_public", "grant execute on function app.fallback_acknowledgement_text() to public;", "0049:"),
                ("text_fn_backend_revoked",
                 "revoke execute on function app.fallback_acknowledgement_text() from app_backend;", "0049:")):
            with self.subTest(drift=label):
                self._assert_rolled_back(_inject(anchor, injected=injected), marker)


    def test_n11_erasure_by_the_non_superuser_owner_on_the_production_role_model(self):
        """K9 on the production role model: app_backend records an acknowledgement; the
        NON-superuser table owner (the operator) cannot NULL the link by hand while the message
        exists (K9), but erasing the message itself succeeds, the FK nulls only the link, the
        count stays 1 and a second acknowledgement remains refused (K8)."""
        import psycopg  # noqa: PLC0415
        from saas import dispatch_intents  # noqa: PLC0415
        from test_s6_0049_fallback_ack_ledger import (  # noqa: PLC0415
            APPROVED, TENANT_ONE_CHANNEL_ID as CHANNEL, TENANT_ONE_ID as TENANT)

        db = self._fresh_db()
        err, state, _ = self._install(db)
        self.assertIsNone(err, (err, state))

        def backend(cur):
            cur.execute("set local role app_backend")
            cur.execute("select set_config('app.tenant_id', %s, true)", (str(TENANT),))

        def intent(cur, conv):
            cur.execute("reset role")
            ev = cur.execute(
                "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key)"
                " values (%s, %s, %s, '254700000000') returning id",
                (TENANT, CHANNEL, "wamid.n11." + uuid.uuid4().hex)).fetchone()[0]
            return dispatch_intents.allocate_message(
                cur, tenant_id=TENANT, channel_id=CHANNEL, conversation_id=conv, body_text=APPROVED,
                send_policy="any_mode", source_event_id=str(ev))

        wa_id = "2547" + uuid.uuid4().hex[:8]
        with self.cluster.connect(BOOTSTRAP, db) as c:
            cur = c.cursor()
            cust = cur.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                               (TENANT, wa_id)).fetchone()[0]
            conv = str(cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id)"
                                   " values (%s, %s, %s) returning id", (TENANT, cust, CHANNEL)).fetchone()[0])
            mid = str(intent(cur, conv))
            backend(cur)
            hid = str(cur.execute(
                "insert into public.handover_requests (tenant_id, wa_id, conversation_id, requested_product,"
                " product_key, dedupe_key, reason, notify_by_worker, fallback_event_count, last_fallback_at)"
                " values (%s, %s, %s, 'Automatic replies unavailable', 'fallback', %s, 'automation_unavailable',"
                " true, 1, clock_timestamp()) returning id",
                (TENANT, wa_id, conv, "fallback:" + uuid.uuid4().hex)).fetchone()[0])
            cur.execute("update public.handover_requests set customer_ack_count = 1,"
                        " last_customer_ack_message_id = %s,"
                        " last_customer_ack_at = (select created_at from public.messages where id = %s)"
                        " where id = %s", (mid, mid, hid))
            c.commit()

        with self.cluster.connect(OPERATOR, db) as c:
            # Manual unlink while the message exists: refused even for the table owner.
            with self.assertRaises(psycopg.Error) as ctx:
                c.execute("update public.handover_requests set last_customer_ack_message_id = null where id = %s",
                          (hid,))
            self.assertEqual(ctx.exception.sqlstate, "23514")
            self.assertIn("fallback_ack K9", ctx.exception.diag.message_primary or "")
            c.rollback()
            # Erasure of the message itself: allowed; FK nulls only the link.
            deleted = c.execute("delete from public.messages where id = %s and tenant_id = %s",
                                (mid, TENANT)).rowcount
            self.assertEqual(deleted, 1)
            c.commit()
            row = c.execute("select customer_ack_count, last_customer_ack_message_id, last_customer_ack_at"
                            " from public.handover_requests where id = %s", (hid,)).fetchone()
            c.commit()
        self.assertEqual(row[0], 1)
        self.assertIsNone(row[1])
        self.assertIsNotNone(row[2])

        with self.cluster.connect(BOOTSTRAP, db) as c:
            cur = c.cursor()
            mid2 = str(intent(cur, conv))
            backend(cur)
            with self.assertRaises(psycopg.Error) as ctx:
                cur.execute("update public.handover_requests set last_customer_ack_message_id = %s,"
                            " last_customer_ack_at = (select created_at from public.messages where id = %s)"
                            " where id = %s", (mid2, mid2, hid))
            self.assertEqual(ctx.exception.sqlstate, "23514")
            self.assertRegex(ctx.exception.diag.message_primary or "", r"^fallback_ack K\d+:")
            c.rollback()


class Migration0049PathPg17Tests(_Migration0049PathTests, unittest.TestCase):
    MAJOR = 17


class Migration0049PathPg18Tests(_Migration0049PathTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
