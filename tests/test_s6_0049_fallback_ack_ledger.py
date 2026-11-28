"""S6 migration 0049: fallback acknowledgement ledger (OD-49-1 strict, one acknowledgement per episode).

Proves at the database level (PG17 and PG18, disposable clusters) the test specification
STAGE3_0049/0049_ADVERSARIAL_TEST_SPEC.md as amended by 0049_PLAN_AMENDMENT_01/02:

* O01-O18 episode lifecycle, K1-K13 invariants (incl. K5' any_mode, K9 erasure, K10' pairing,
  K12 no reopen, K13 reason fixed), the approved text (O16, owner decision Q-49-2);
* KU-1/KU-2 an uncertain acknowledgement is never resent and never replaced;
* K-S1/K-S3 stale backlog: one acknowledgement per customer;
* K-X3..K-X7 tenant isolation, role privileges, catalogue properties, search-path attack;
* K-47-1 interaction with the 0047 notification claim.

The migration path (MIG-49: real runner, non-superuser, failure injection, lock profile) is in
``test_migration_0049_path.py``. The J1/TB application code does not exist yet (S6-9/S6-10);
``_Db.tb`` below implements the plan's section 4 application contract so the database rules can
be exercised the way the worker will use them.

Every behaviour test runs in one transaction that is rolled back. The concurrency tests commit
their own fixture rows and remove them with the migration-level connection.
"""

from __future__ import annotations

import re
import threading
import unittest
import uuid
from pathlib import Path

from psycopg import errors

try:
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_TWO_CHANNEL_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
    )
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_TWO_CHANNEL_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
    )

from platform_admin.services import dispatch_engine
from saas import dispatch_intents

MIGRATION = (
    Path(__file__).resolve().parents[1] / "db" / "migrations" / "0049_fallback_acknowledgement_ledger.sql"
)
CHANNELS = {TENANT_ONE_ID: TENANT_ONE_CHANNEL_ID, TENANT_TWO_ID: TENANT_TWO_CHANNEL_ID}
FALLBACK = "automation_unavailable"
APPROVED = ("Sorry, we cannot reply automatically right now. A member of our team will get back to "
            "you as soon as possible.")
TRIGGER_FN = "app.enforce_fallback_ack_ledger()"
TEXT_FN = "app.fallback_acknowledgement_text()"


def _code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


# =====================================================================================
# Static checks on the migration file
# =====================================================================================
class Migration0049FileTests(unittest.TestCase):
    def test_additive_only(self):
        code = _code(MIGRATION).lower()
        for forbidden in ("drop table", "drop column", "drop trigger", "drop function", "truncate",
                          "delete from", "update public.", "insert into"):
            self.assertNotIn(forbidden, code)
        self.assertEqual(re.findall(r"drop constraint (\w+)", code), ["handover_requests_reason_check"])

    def test_reason_domain_is_the_0045_list_plus_fallback_not_valid_then_validated(self):
        code = _code(MIGRATION)
        self.assertRegex(
            code,
            r"check \(reason in \('unlisted_product', 'unavailable_variant', 'custom_order',\s+"
            r"'customer_request', 'quotation_request', 'delivery_charge',\s+"
            r"'automation_unavailable'\)\)\s+not valid;")
        self.assertIn("validate constraint handover_requests_reason_check", code)

    def test_grants_are_exact(self):
        code = _code(MIGRATION)
        self.assertEqual(re.findall(r"\bgrant ([^;]*?);", code),
                         ["execute on function app.fallback_acknowledgement_text() to app_backend"])

    def test_every_trigger_refusal_is_23514_with_the_prefix(self):
        code = _code(MIGRATION)
        body = code[code.index("function app.enforce_fallback_ack_ledger()"):]
        body = body[: body.index("$$;")]
        raises = re.findall(r"raise exception using errcode = '(\d+)',\s+message = '([^']*)", body)
        self.assertGreaterEqual(len(raises), 15)
        for errcode, message in raises:
            self.assertEqual(errcode, "23514", message)
            self.assertRegex(message, r"^fallback_ack K\d+: ")

    def test_trigger_reads_only_schema_qualified_relations(self):
        code = _code(MIGRATION)
        body = code[code.index("function app.enforce_fallback_ack_ledger()"):]
        body = body[: body.index("$$;")]
        for table in re.findall(r"(?<!distinct )\b(?:from|join)\s+([\w.]+)", body):
            self.assertTrue(table.startswith("public."), table)


# =====================================================================================
# Database fixture
# =====================================================================================
class _Db:
    """One superuser connection inside one transaction; always rolled back."""

    def __init__(self, conn=None):
        self.conn = conn or _connect()
        self.cur = self.conn.cursor()
        self._sp = 0

    def close(self):
        self.conn.rollback()
        self.conn.close()

    def one(self, sql, params=()):
        self.cur.execute(sql, params)
        return self.cur.fetchone()

    def all(self, sql, params=()):
        self.cur.execute(sql, params)
        return self.cur.fetchall()

    def run(self, sql, params=()):
        self.cur.execute(sql, params)
        return self.cur.rowcount

    def fails(self, sql, params=()):
        """Run ``sql`` (or a callable) in a savepoint; return the database error or None."""
        self._sp += 1
        name = f"sp{self._sp}"
        self.cur.execute(f"savepoint {name}")
        try:
            if callable(sql):
                sql()
            else:
                self.cur.execute(sql, params)
        except errors.Error as error:
            self.cur.execute(f"rollback to savepoint {name}")
            return error
        self.cur.execute(f"release savepoint {name}")
        return None

    # ---- context ----------------------------------------------------------------
    def as_backend(self, tenant_id):
        self.run("reset role")
        self.run("set local role app_backend")
        self.run("select set_config('app.tenant_id', %s, true)", (str(tenant_id) if tenant_id else "",))
        self.run("select set_config('request.jwt.claims', '', true)")

    def reset(self):
        self.run("reset role")
        self.run("select set_config('app.tenant_id', '', true)")

    # ---- rows (created as the migration-level role) ----------------------------
    def customer(self, tenant_id=TENANT_ONE_ID):
        """A customer and a conversation; returns (wa_id, conversation_id)."""
        self.reset()
        wa_id = "2547" + uuid.uuid4().hex[:8]
        customer = self.one("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                            (tenant_id, wa_id))[0]
        conv = self.one("insert into public.conversations (tenant_id, customer_id, channel_id)"
                        " values (%s, %s, %s) returning id", (tenant_id, customer, CHANNELS[tenant_id]))[0]
        return wa_id, str(conv)

    def event(self, tenant_id=TENANT_ONE_ID):
        self.reset()
        return str(self.one(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key)"
            " values (%s, %s, %s, '254700000000') returning id",
            (tenant_id, CHANNELS[tenant_id], "wamid.in." + uuid.uuid4().hex))[0])

    def intent(self, conv, *, tenant_id=TENANT_ONE_ID, text=APPROVED, policy="any_mode", event="auto"):
        """A pending FIFO outbound intent through the real allocation helper."""
        if event == "auto":
            event = self.event(tenant_id)
        self.reset()
        return dispatch_intents.allocate_message(
            self.cur, tenant_id=tenant_id, channel_id=CHANNELS[tenant_id], conversation_id=conv,
            body_text=text, send_policy=policy, source_event_id=event)

    def episode(self, wa_id, conv, *, tenant_id=TENANT_ONE_ID, product_key="fallback", reason=FALLBACK,
                as_backend=True):
        if as_backend:
            self.as_backend(tenant_id)
        fallback = reason == FALLBACK
        hid = str(self.one(
            "insert into public.handover_requests (tenant_id, wa_id, conversation_id, requested_product,"
            " product_key, dedupe_key, reason, notify_by_worker, fallback_event_count, last_fallback_at)"
            " values (%s, %s, %s, 'Automatic replies unavailable', %s, %s, %s, true, %s,"
            "         case when %s then clock_timestamp() end) returning id",
            (tenant_id, wa_id, conv, product_key, "fallback:" + uuid.uuid4().hex, reason,
             1 if fallback else 0, fallback))[0])
        self.reset()
        return hid

    def ack(self, hid, mid, *, tenant_id=TENANT_ONE_ID, at="created_at"):
        """Record ``mid`` as the episode's acknowledgement (as app_backend)."""
        self.as_backend(tenant_id)
        time_sql = ("(select created_at from public.messages where id = %s)" if at == "created_at"
                    else "clock_timestamp()")
        params = (mid, mid, hid) if at == "created_at" else (mid, hid)
        return self.run(
            "update public.handover_requests set customer_ack_count = 1, last_customer_ack_message_id = %s,"
            f" last_customer_ack_at = {time_sql} where id = %s", params)

    def add_event(self, hid, *, tenant_id=TENANT_ONE_ID, step=1, time_sql="clock_timestamp()"):
        self.as_backend(tenant_id)
        return self.run(
            f"update public.handover_requests set fallback_event_count = fallback_event_count + {int(step)},"
            f" last_fallback_at = {time_sql} where id = %s", (hid,))

    def row(self, hid):
        self.reset()
        self.cur.execute("select * from public.handover_requests where id = %s", (hid,))
        cols = [d.name for d in self.cur.description]
        values = self.cur.fetchone()
        return dict(zip(cols, values)) if values else None

    def set_status(self, hid, status, *, tenant_id=TENANT_ONE_ID):
        """Staff handling (0047: pending/notified/failed/uncertain/in_progress/resolved -> in_progress or
        resolved needs no action row), or any status for a legacy row, as app_backend."""
        self.as_backend(tenant_id)
        n = self.run("update public.handover_requests set status = %s where id = %s", (status, hid))
        self.reset()
        return n

    def resolve(self, hid, *, tenant_id=TENANT_ONE_ID):
        """Staff close the episode (0047 staff handling)."""
        self.as_backend(tenant_id)
        n = self.run("update public.handover_requests set status = 'resolved', resolved_at = now() where id = %s",
                     (hid,))
        self.reset()
        return n

    # ---- the plan's section 4 application contract (J1/TB, not yet implemented) ----
    def tb(self, tenant_id, wa_id, conv, event_id):
        """One fallback event for a customer, as the worker's TB will record it."""
        self.as_backend(tenant_id)
        row = self.one(
            "select id, customer_ack_count from public.handover_requests"
            " where tenant_id = %s and wa_id = %s and reason = %s and status <> 'resolved' for update",
            (tenant_id, wa_id, FALLBACK))
        if row is None:
            hid = str(self.one(
                "insert into public.handover_requests (tenant_id, wa_id, conversation_id, requested_product,"
                " product_key, dedupe_key, reason, notify_by_worker, fallback_event_count, last_fallback_at)"
                " values (%s, %s, %s, 'Automatic replies unavailable', 'fallback', %s, %s, true, 1,"
                " clock_timestamp()) returning id",
                (tenant_id, wa_id, conv, "fallback:" + event_id, FALLBACK))[0])
            mid = dispatch_intents.allocate_message(
                self.cur, tenant_id=tenant_id, channel_id=CHANNELS[tenant_id], conversation_id=conv,
                body_text=self.one("select app.fallback_acknowledgement_text()")[0], send_policy="any_mode",
                source_event_id=event_id)
            self.run("update public.handover_requests set customer_ack_count = 1,"
                     " last_customer_ack_message_id = %s,"
                     " last_customer_ack_at = (select created_at from public.messages where id = %s)"
                     " where id = %s", (mid, mid, hid))
            return hid, mid
        self.run("update public.handover_requests set fallback_event_count = fallback_event_count + 1,"
                 " last_fallback_at = clock_timestamp() where id = %s", (row[0],))
        return str(row[0]), None


def _sqlstate(error):
    return getattr(error, "sqlstate", None)


class _DbTest(SaasDatabaseTestCase):
    def setUp(self):
        self.db = _Db()

    def tearDown(self):
        self.db.close()

    def assertFails(self, error, sqlstate="23514", contains=None):
        self.assertIsNotNone(error, "statement unexpectedly succeeded")
        if sqlstate:
            self.assertEqual(_sqlstate(error), sqlstate, str(error))
        if contains:
            self.assertIn(contains, str(error))

    def assertSucceeds(self, error):
        self.assertIsNone(error, str(error))

    def acked_episode(self, tenant_id=TENANT_ONE_ID):
        wa_id, conv = self.db.customer(tenant_id)
        hid = self.db.episode(wa_id, conv, tenant_id=tenant_id)
        mid = self.db.intent(conv, tenant_id=tenant_id)
        self.assertEqual(self.db.ack(hid, mid, tenant_id=tenant_id), 1)
        self.db.reset()
        return wa_id, conv, hid, mid


# =====================================================================================
# Structure and catalogue (K-X4, K-X6)
# =====================================================================================
class StructureTests(_DbTest):
    def test_kx6_trigger_function_is_invoker_pinned_and_owner_only(self):
        definer, config = self.db.one(
            "select prosecdef, proconfig from pg_proc where oid = %s::regprocedure", (TRIGGER_FN,))
        self.assertFalse(definer)
        self.assertEqual(config, ["search_path=pg_catalog, pg_temp"])
        grantees = self.db.all(
            "select coalesce(g.rolname, 'PUBLIC') from pg_proc p"
            " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
            " left join pg_roles g on g.oid = x.grantee"
            " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner",
            (TRIGGER_FN,))
        self.assertEqual(grantees, [])

    def test_text_function_returns_the_approved_text_and_only_app_backend_may_call_it(self):
        self.assertEqual(self.db.one(f"select {TEXT_FN}")[0], APPROVED)
        grantees = {r[0] for r in self.db.all(
            "select coalesce(g.rolname, 'PUBLIC') from pg_proc p"
            " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
            " left join pg_roles g on g.oid = x.grantee"
            " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner",
            (TEXT_FN,))}
        self.assertEqual(grantees, {"app_backend"})

    def test_trigger_is_before_insert_or_update_for_each_row(self):
        row = self.db.one(
            "select tgtype, tgenabled from pg_trigger where tgrelid = 'public.handover_requests'::regclass"
            " and tgname = 'handover_requests_fallback_ack_guard'")
        self.assertIsNotNone(row)
        tgtype, enabled = row
        self.assertEqual(enabled, "O")
        # ROW (1) | BEFORE (2) | INSERT (4) | UPDATE (16)
        self.assertEqual(tgtype & (1 | 2 | 4 | 8 | 16 | 32), 1 | 2 | 4 | 16)

    def test_all_new_constraints_are_validated(self):
        rows = self.db.all(
            "select conname, convalidated from pg_constraint where conrelid = 'public.handover_requests'::regclass"
            " and conname in ('handover_requests_reason_check', 'handover_requests_ack_once_per_episode',"
            " 'handover_requests_ack_pairing', 'handover_requests_fallback_count_check',"
            " 'handover_requests_fallback_event_pairing', 'handover_requests_ack_fallback_only',"
            " 'handover_requests_ack_message_fkey')")
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(v for _, v in rows), rows)
        self.assertEqual(self.db.one("select convalidated from pg_constraint where conname = 'messages_id_tenant_key'"
                                     " and conrelid = 'public.messages'::regclass"), (True,))

    def test_app_backend_privileges_on_handover_requests_unchanged(self):
        privs = {p: self.db.one("select has_table_privilege('app_backend', 'public.handover_requests', %s)", (p,))[0]
                 for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")}
        self.assertEqual(privs, {"SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": False, "TRUNCATE": False})

    def test_kx4_exposed_and_platform_roles_cannot_write_the_ledger(self):
        for role in ("anon", "authenticated", "service_role", "saas_platform_admin"):
            if self.db.one("select 1 from pg_roles where rolname = %s", (role,)) is None:
                continue
            with self.subTest(role=role):
                def go(role=role):
                    self.db.run(f"set local role {role}")
                    self.db.run("update public.handover_requests set customer_ack_count = 1 where false")
                self.assertFails(self.db.fails(go), "42501")
                self.db.reset()

    def test_app_backend_cannot_replace_the_approved_text(self):
        def go():
            self.db.as_backend(TENANT_ONE_ID)
            self.db.run("create or replace function app.fallback_acknowledgement_text() returns text"
                        " language sql as $f$ select 'anything'::text $f$")
        self.assertFails(self.db.fails(go), "42501")


# =====================================================================================
# Episode lifecycle (O-series)
# =====================================================================================
class LifecycleTests(_DbTest):
    def test_o01_first_fallback_records_one_acknowledgement(self):
        wa_id, conv = self.db.customer()
        event = self.db.event()
        hid, mid = self.db.tb(TENANT_ONE_ID, wa_id, conv, event)
        self.assertIsNotNone(mid)
        row = self.db.row(hid)
        created = self.db.one("select created_at from public.messages where id = %s", (mid,))[0]
        self.assertEqual((row["customer_ack_count"], row["last_customer_ack_message_id"],
                          row["last_customer_ack_at"], row["fallback_event_count"]),
                         (1, uuid.UUID(mid), created, 1))
        self.assertIsNotNone(row["last_fallback_at"])
        self.assertEqual(self.db.one("select send_policy, dispatch_state from public.messages where id = %s", (mid,)),
                         ("any_mode", "pending"))

    def _second_ack_refused(self, first_state):
        wa_id, conv, hid, mid = self.acked_episode()
        if first_state != "pending":
            self.move_message(mid, first_state)
        other = self.db.intent(conv)
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, other)), contains="fallback_ack K8:")
        self.assertEqual(self.db.row(hid)["last_customer_ack_message_id"], uuid.UUID(mid))

    def move_message(self, mid, state):
        self.db.reset()
        if state == "failed":
            self.db.run("update public.messages set dispatch_state = %s where id = %s", (state, mid))
            return
        if state == "suppressed":
            # 0051 (C-6): an any_mode acknowledgement is never bulk- or mode-suppressed; its only route to
            # suppressed is the owner's audited uncertain -> suppressed reconciliation (0046).
            self.move_message(mid, "uncertain")
            self.db.reset()
            tenant, conv, seq = self.db.one("select tenant_id, conversation_id, dispatch_seq from public.messages"
                                            " where id = %s", (mid,))
            owner = self.db.one("select user_id from public.tenant_users where tenant_id = %s and role = 'owner'"
                                " and status = 'active' order by user_id limit 1", (tenant,))[0]
            self.db.run("set local role app_backend")
            self.db.run("select set_config('app.tenant_id', %s, true)", (str(tenant),))
            self.db.run("select set_config('request.jwt.claims', %s, true)", ('{"sub": "%s"}' % owner,))
            audit = self.db.one(
                "insert into public.dispatch_reconciliation_events (tenant_id, conversation_id, source_kind,"
                " source_id, dispatch_seq, from_state, from_stage, to_state, actor_user_id, actor_role, reason_code,"
                " evidence) values (%s, %s, 'message', %s, %s, 'uncertain', 'send', 'suppressed', %s, 'owner',"
                " 'message_no_longer_needed', '{}'::jsonb) returning id", (tenant, conv, mid, seq, owner))[0]
            self.db.run("update public.messages set dispatch_state = 'suppressed', uncertain_stage = null,"
                        " last_reconciliation_event_id = %s where id = %s", (audit, mid))
            self.db.run("select set_config('request.jwt.claims', '', true)")
            self.db.reset()
            self.assertEqual(self.db.one("select dispatch_state from public.messages where id = %s", (mid,))[0],
                             "suppressed")
            return
        self.db.run("update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(),"
                    " claim_generation = claim_generation + 1, claim_expires_at = clock_timestamp() + interval '1 minute',"
                    " dispatched_at = clock_timestamp() where id = %s", (mid,))
        if state == "sent":
            self.db.run("update public.messages set dispatch_state = 'sent', provider_message_id = %s,"
                        " claim_token = null, claim_expires_at = null where id = %s", ("wamid.out." + uuid.uuid4().hex, mid))
        elif state == "uncertain":
            self.db.run("update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
                        " claim_token = null, claim_expires_at = null where id = %s", (mid,))
        self.assertEqual(self.db.one("select dispatch_state from public.messages where id = %s", (mid,))[0], state)

    def test_o02_second_ack_while_first_pending(self):
        self._second_ack_refused("pending")

    def test_o03_second_ack_long_after_the_first_has_no_window(self):
        wa_id, conv, hid, mid = self.acked_episode()
        self.db.run("update public.messages set created_at = created_at - interval '11 minutes' where id = %s", (mid,))
        other = self.db.intent(conv)
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, other)), contains="fallback_ack K8:")

    def test_o04_second_ack_after_uncertain(self):
        self._second_ack_refused("uncertain")

    def test_o05_second_ack_after_sent(self):
        self._second_ack_refused("sent")

    def test_o06_second_ack_after_failed(self):
        self._second_ack_refused("failed")

    def test_o07_second_ack_after_suppressed(self):
        self._second_ack_refused("suppressed")

    def test_o08_new_failure_while_open_records_an_event_and_no_intent(self):
        wa_id, conv = self.db.customer()
        hid, _ = self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event())
        before = self.db.row(hid)
        intents = self.db.one("select count(*) from public.messages where conversation_id = %s", (conv,))[0]
        hid2, mid2 = self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event())
        after = self.db.row(hid)
        self.assertEqual((hid2, mid2), (hid, None))
        self.assertEqual(after["fallback_event_count"], 2)
        self.assertGreater(after["last_fallback_at"], before["last_fallback_at"])
        self.assertEqual(after["customer_ack_count"], 1)
        self.assertEqual(self.db.one("select count(*) from public.messages where conversation_id = %s", (conv,))[0],
                         intents)

    def test_o09_after_resolved_the_next_failure_opens_a_new_episode_with_one_ack(self):
        wa_id, conv = self.db.customer()
        hid1, mid1 = self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event())
        self.assertEqual(self.db.resolve(hid1), 1)
        hid2, mid2 = self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event())
        self.assertNotEqual(hid1, hid2)
        self.assertIsNotNone(mid2)
        rows = self.db.all("select status, customer_ack_count from public.handover_requests where wa_id = %s"
                           " order by created_at, status", (wa_id,))
        self.assertEqual(sorted(rows), [("pending", 1), ("resolved", 1)])

    def test_o10_second_open_episode_same_product_key_refused(self):
        wa_id, conv = self.db.customer()
        self.db.episode(wa_id, conv)
        self.assertFails(self.db.fails(lambda: self.db.episode(wa_id, conv)), "23505")

    def test_o10b_second_open_episode_different_product_key_refused(self):
        wa_id, conv = self.db.customer()
        self.db.episode(wa_id, conv, product_key="fallback-a")
        error = self.db.fails(lambda: self.db.episode(wa_id, conv, product_key="fallback-b"))
        self.assertFails(error, "23505", contains="handover_requests_open_fallback_unique")

    def test_o10_other_reason_rows_for_the_same_customer_are_unaffected(self):
        wa_id, conv = self.db.customer()
        self.db.episode(wa_id, conv)
        self.assertSucceeds(self.db.fails(
            lambda: self.db.episode(wa_id, conv, reason="unlisted_product", product_key="cake")))

    def test_o11_resolved_episode_accepts_no_ack_and_no_event(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        self.assertEqual(self.db.resolve(hid), 1)
        mid = self.db.intent(conv)
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, mid)), contains="fallback_ack K11:")
        self.assertFails(self.db.fails(lambda: self.db.add_event(hid)), contains="fallback_ack K11:")

    def test_o13_negative_controls(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        good = self.db.intent(conv)
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails("update public.handover_requests set customer_ack_count = 1,"
                                       " last_customer_ack_at = now() where id = %s", (hid,)),
                         contains="fallback_ack K3:")
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, good, at="now")), contains="fallback_ack K4:")
        self.db.reset()
        legacy = str(self.db.one(
            "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, body_text)"
            " values (%s, %s, %s, 'outbound', 'assistant', %s) returning id",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], conv, APPROVED))[0])
        inbound = str(self.db.one(
            "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, body_text)"
            " values (%s, %s, %s, 'inbound', 'customer', %s) returning id",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], conv, APPROVED))[0])
        no_event = self.db.intent(conv, event=None)
        other_wa, other_conv = self.db.customer()
        other_customer = self.db.intent(other_conv)
        for label, mid in (("legacy non-FIFO", legacy), ("inbound", inbound), ("no source event", no_event),
                           ("another customer", other_customer)):
            with self.subTest(case=label):
                self.assertFails(self.db.fails(lambda mid=mid: self.db.ack(hid, mid)), contains="fallback_ack K5:")
        # K2: the ledger on a non-fallback handover.
        other_hid = self.db.episode(wa_id, conv, reason="unlisted_product", product_key="cake")
        self.assertFails(self.db.fails(lambda: self.db.ack(other_hid, good)), contains="fallback_ack K2:")
        self.assertFails(self.db.fails(lambda: self.db.add_event(other_hid)),
                         contains="handover_requests_ack_fallback_only")

    def test_o14_event_counter_rules(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        self.assertFails(self.db.fails(lambda: self.db.add_event(hid, step=2)), contains="fallback_ack K10:")
        self.assertFails(self.db.fails(lambda: self.db.add_event(hid, time_sql="last_fallback_at - interval '1 second'")),
                         contains="fallback_ack K10:")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails("update public.handover_requests set last_fallback_at = clock_timestamp()"
                                       " where id = %s", (hid,)), contains="fallback_ack K10:")

    def test_o15_k9_erasure_keeps_count_and_time_and_still_refuses_a_second_ack(self):
        wa_id, conv, hid, mid = self.acked_episode()
        before = self.db.row(hid)
        self.db.reset()
        self.assertEqual(self.db.run("delete from public.messages where id = %s", (mid,)), 1)
        after = self.db.row(hid)
        self.assertIsNone(after["last_customer_ack_message_id"])
        self.assertEqual((after["customer_ack_count"], after["last_customer_ack_at"]),
                         (1, before["last_customer_ack_at"]))
        other = self.db.intent(conv)
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, other)), contains="fallback_ack K8:")

    def test_o15_k9_manual_null_while_the_message_exists_is_refused(self):
        wa_id, conv, hid, mid = self.acked_episode()
        for who in ("backend", "owner"):
            with self.subTest(actor=who):
                if who == "backend":
                    self.db.as_backend(TENANT_ONE_ID)
                else:
                    self.db.reset()
                self.assertFails(self.db.fails(
                    "update public.handover_requests set last_customer_ack_message_id = null where id = %s", (hid,)),
                    contains="fallback_ack K9:")

    def test_o15_k9_multi_row_erasure_and_cascade(self):
        rows = [self.acked_episode() for _ in range(3)]
        self.db.reset()
        self.assertEqual(self.db.run("delete from public.messages where id = any(%s::uuid[])",
                                     ([r[3] for r in rows],)), 3)
        for _, _, hid, _ in rows:
            row = self.db.row(hid)
            self.assertEqual((row["last_customer_ack_message_id"], row["customer_ack_count"]), (None, 1))

    def test_o15_k9_same_transaction_mixed_null_refused(self):
        a = self.acked_episode()
        b = self.acked_episode()
        self.db.reset()
        self.db.run("delete from public.messages where id = %s", (a[3],))
        self.assertFails(self.db.fails(
            "update public.handover_requests set last_customer_ack_message_id = null where id = any(%s::uuid[])",
            ([a[2], b[2]],)), contains="fallback_ack K9:")

    def test_o16_approved_text_required(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        for text in ("Hello", APPROVED + " ", APPROVED.lower(), None):
            with self.subTest(text=text):
                mid = self.db.intent(conv, text=text)
                self.assertFails(self.db.fails(lambda mid=mid: self.db.ack(hid, mid)),
                                 contains="fallback_ack K5: the acknowledgement must carry the approved text")
        mid = self.db.intent(conv)
        self.assertEqual(self.db.ack(hid, mid), 1)

    def test_o16_text_is_the_same_for_every_tenant(self):
        for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
            with self.subTest(tenant=tenant):
                wa_id, conv = self.db.customer(tenant)
                hid = self.db.episode(wa_id, conv, tenant_id=tenant)
                self.db.as_backend(tenant)
                self.assertEqual(self.db.one(f"select {TEXT_FN}")[0], APPROVED)
                self.db.reset()
                self.assertEqual(self.db.ack(hid, self.db.intent(conv, tenant_id=tenant), tenant_id=tenant), 1)
                self.db.reset()


# =====================================================================================
# K-series details: K1, K5', K7, K12, K13, K10' matrix
# =====================================================================================
class InvariantTests(_DbTest):
    def _insert(self, wa_id, conv, *, reason=FALLBACK, count=1, time="clock_timestamp()", extra_cols="", extra_vals=""):
        self.db.as_backend(TENANT_ONE_ID)
        return self.db.fails(
            "insert into public.handover_requests (tenant_id, wa_id, conversation_id, requested_product, product_key,"
            f" dedupe_key, reason, notify_by_worker, fallback_event_count, last_fallback_at{extra_cols})"
            f" values (%s, %s, %s, 'x', %s, %s, %s, true, %s, {time}{extra_vals})",
            (TENANT_ONE_ID, wa_id, conv, "k-" + uuid.uuid4().hex[:6], "dk-" + uuid.uuid4().hex, reason, count))

    def test_k1_insert_rules(self):
        wa_id, conv = self.db.customer()
        mid = self.db.intent(conv)
        self.assertFails(self._insert(wa_id, conv, count=2), contains="fallback_ack K1:")
        self.assertFails(self._insert(wa_id, conv, count=0, time="null"), contains="fallback_ack K1:")
        self.assertFails(self._insert(wa_id, conv, extra_cols=", customer_ack_count, last_customer_ack_at",
                                      extra_vals=", 1, now()"), contains="fallback_ack K1:")
        self.assertFails(self._insert(wa_id, conv, extra_cols=", last_customer_ack_message_id",
                                      extra_vals=f", '{mid}'"), contains="fallback_ack K1:")
        self.assertFails(self._insert(wa_id, conv, reason="unlisted_product", count=1), contains="fallback_ack K1:")
        self.assertSucceeds(self._insert(wa_id, conv, reason="unlisted_product", count=0, time="null"))
        self.assertSucceeds(self._insert(wa_id, conv))

    def test_o17_k10_prime_matrix(self):
        wa_id, conv = self.db.customer()
        # O17-1..4 (insert)
        self.assertSucceeds(self._insert(wa_id, conv))
        self.assertFails(self._insert(wa_id, conv, time="null"), contains="fallback_ack K10:")
        self.assertFails(self._insert(wa_id, conv, reason="unlisted_product", count=0, time="clock_timestamp()"),
                         contains="fallback_ack K10:")
        self.assertSucceeds(self._insert(wa_id, conv, reason="unlisted_product", count=0, time="null"))
        hid = self.db.one("select id from public.handover_requests where wa_id = %s and reason = %s",
                          (wa_id, FALLBACK))[0]
        # O17-5..11 (update)
        cases = (
            ("O17-6 equal time", "fallback_event_count + 1", "last_fallback_at", "K10"),
            ("O17-7 earlier time", "fallback_event_count + 1", "last_fallback_at - interval '1 ms'", "K10"),
            ("O17-8 time only", "fallback_event_count", "clock_timestamp()", "K10"),
            ("O17-9 +2", "fallback_event_count + 2", "clock_timestamp()", "K10"),
            ("O17-10 -1", "fallback_event_count - 1", "last_fallback_at", "K10"),
            ("O17-11 NULL time", "fallback_event_count", "null", "K10"),
        )
        self.db.as_backend(TENANT_ONE_ID)
        for label, count_sql, time_sql, k in cases:
            with self.subTest(case=label):
                self.assertFails(self.db.fails(
                    f"update public.handover_requests set fallback_event_count = {count_sql},"
                    f" last_fallback_at = {time_sql} where id = %s", (hid,)), contains=f"fallback_ack {k}:")
        self.assertEqual(self.db.run("update public.handover_requests set fallback_event_count = fallback_event_count + 1,"
                                     " last_fallback_at = clock_timestamp() where id = %s", (hid,)), 1)  # O17-5

    def test_k5p1_ai_active_only_ack_refused(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        mid = self.db.intent(conv, policy="ai_active_only")
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, mid)), contains="send_policy any_mode")

    def test_k5p2_any_mode_ack_is_claimed_after_handover_and_ai_only_is_suppressed(self):
        wa_id, conv = self.db.customer()
        control = self.db.intent(conv, policy="ai_active_only")  # ahead of the ack in the queue
        hid = self.db.episode(wa_id, conv)
        mid = self.db.intent(conv)
        self.db.ack(hid, mid)
        self.db.reset()
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (conv,))
        self.db.as_backend(TENANT_ONE_ID)
        claim = dispatch_engine.claim_head(self.db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=30)
        self.assertIsNotNone(claim)
        self.assertEqual(str(claim.source_id), mid)
        self.db.reset()
        self.assertEqual(self.db.one("select dispatch_state from public.messages where id = %s", (control,))[0],
                         "suppressed")
        self.assertEqual(self.db.one("select dispatch_state from public.messages where id = %s", (mid,))[0],
                         "dispatched")

    def test_k5_other_conversation_of_the_same_customer_refused(self):
        wa_id, conv = self.db.customer()
        customer = self.db.one("select customer_id from public.conversations where id = %s", (conv,))[0]
        conv2 = str(self.db.one("insert into public.conversations (tenant_id, customer_id, channel_id, status)"
                                " values (%s, %s, %s, 'closed') returning id",
                                (TENANT_ONE_ID, customer, CHANNELS[TENANT_ONE_ID]))[0])
        hid = self.db.episode(wa_id, conv)
        mid = self.db.intent(conv2)
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, mid)), contains="fallback_ack K5:")

    def test_k5_dispatched_intent_refused(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        mid = self.db.intent(conv)
        self.db.run("update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(),"
                    " claim_generation = 1, claim_expires_at = clock_timestamp() + interval '1 minute',"
                    " dispatched_at = clock_timestamp() where id = %s", (mid,))
        self.assertFails(self.db.fails(lambda: self.db.ack(hid, mid)), contains="fallback_ack K5:")

    def test_k5_episode_without_conversation_accepts_a_same_customer_ack(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, None)
        self.assertEqual(self.db.ack(hid, self.db.intent(conv)), 1)

    def test_k7_one_message_acknowledges_one_episode(self):
        wa_id, conv, hid, mid = self.acked_episode()
        self.assertEqual(self.db.resolve(hid), 1)
        hid2 = self.db.episode(wa_id, conv)
        self.assertFails(self.db.fails(lambda: self.db.ack(hid2, mid)), "23505",
                         contains="handover_requests_ack_message_unique")

    def test_k12_resolved_fallback_episode_cannot_be_reopened(self):
        wa_id, conv, hid, mid = self.acked_episode()
        self.assertEqual(self.db.resolve(hid), 1)
        for status in ("in_progress", "pending"):
            with self.subTest(to=status):
                self.assertFails(self.db.fails(lambda s=status: self.db.set_status(hid, s)),
                                 contains="fallback_ack K12:")
        # resolved -> resolved with another column is fine
        self.assertSucceeds(self.db.fails("update public.handover_requests set details = '{\"note\": 1}'"
                                          " where id = %s", (hid,)))

    def test_k12_2_non_fallback_rows_keep_the_0047_reopen(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv, reason="unlisted_product", product_key="cake")
        legacy = str(self.db.one(
            "insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key, dedupe_key, status)"
            " values (%s, %s, 'Cake', 'cake2', %s, 'resolved') returning id",
            (TENANT_ONE_ID, wa_id, "dk-" + uuid.uuid4().hex))[0])
        self.assertSucceeds(self.db.fails(lambda: self.db.set_status(legacy, "in_progress")))

    def test_o18_k13_reason_is_fixed(self):
        wa_id, conv = self.db.customer()
        fb = self.db.episode(wa_id, conv)
        other = self.db.episode(wa_id, conv, reason="unlisted_product", product_key="cake")
        self.db.as_backend(TENANT_ONE_ID)
        # (a) non-fallback -> fallback
        self.assertFails(self.db.fails("update public.handover_requests set reason = %s where id = %s",
                                       (FALLBACK, other)), contains="fallback_ack K13:")
        # (b) fallback -> non-fallback
        self.assertFails(self.db.fails("update public.handover_requests set reason = 'custom_order' where id = %s",
                                       (fb,)), contains="fallback_ack K13:")
        # (c) a resolved non-fallback row reopened as fallback in one statement
        self.db.reset()
        resolved = str(self.db.one(
            "insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key, dedupe_key, status)"
            " values (%s, %s, 'Cake', 'cake3', %s, 'resolved') returning id",
            (TENANT_ONE_ID, wa_id, "dk-" + uuid.uuid4().hex))[0])
        self.assertFails(self.db.fails(
            "update public.handover_requests set status = 'pending', reason = %s, fallback_event_count = 1,"
            " last_fallback_at = clock_timestamp() where id = %s", (FALLBACK, resolved)), contains="fallback_ack K13:")
        # other reasons may still change among themselves (8406072 never does, 0049 does not forbid it)
        self.assertSucceeds(self.db.fails("update public.handover_requests set reason = 'custom_order' where id = %s",
                                          (other,)))


# =====================================================================================
# Uncertain / no resend (KU), stale backlog (K-S), isolation (K-X), 0047 (K-47)
# =====================================================================================
class NoResendAndBacklogTests(_DbTest):
    def test_ku1_uncertain_ack_blocks_the_head_and_is_never_reclaimed(self):
        wa_id, conv = self.db.customer()
        hid, mid = self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event())
        self.db.as_backend(TENANT_ONE_ID)
        claim = dispatch_engine.claim_head(self.db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=30)
        self.assertEqual(str(claim.source_id), mid)
        self.db.reset()
        self.db.run("update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
                    " claim_token = null, claim_expires_at = null where id = %s", (mid,))
        gen = self.db.one("select claim_generation from public.messages where id = %s", (mid,))[0]
        self.db.as_backend(TENANT_ONE_ID)
        for _ in range(5):
            self.assertIsNone(dispatch_engine.claim_head(self.db.cur, tenant_id=TENANT_ONE_ID,
                                                         conversation_id=conv, lease_s=30))
        self.db.reset()
        self.assertEqual(self.db.one("select dispatch_state, claim_generation from public.messages where id = %s",
                                     (mid,)), ("uncertain", gen))

    def test_ku2_new_failure_with_uncertain_ack_records_event_only(self):
        wa_id, conv = self.db.customer()
        hid, mid = self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event())
        self.db.reset()
        self.db.run("update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(),"
                    " claim_generation = 1, claim_expires_at = clock_timestamp() + interval '1 minute',"
                    " dispatched_at = clock_timestamp() where id = %s", (mid,))
        self.db.run("update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
                    " claim_token = null, claim_expires_at = null where id = %s", (mid,))
        n = self.db.one("select count(*) from public.messages where conversation_id = %s", (conv,))[0]
        self.assertEqual(self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event()), (hid, None))
        self.assertEqual(self.db.one("select count(*) from public.messages where conversation_id = %s", (conv,))[0], n)
        self.assertEqual(self.db.row(hid)["fallback_event_count"], 2)

    def test_ks1_twenty_stale_events_one_ack(self):
        wa_id, conv = self.db.customer()
        acks = [self.db.tb(TENANT_ONE_ID, wa_id, conv, self.db.event())[1] for _ in range(20)]
        self.assertEqual(len([a for a in acks if a]), 1)
        self.db.reset()
        self.assertEqual(self.db.all("select fallback_event_count, customer_ack_count from public.handover_requests"
                                     " where wa_id = %s", (wa_id,)), [(20, 1)])

    def test_ks3_three_customers_and_another_tenant(self):
        people = [(TENANT_ONE_ID, *self.db.customer()) for _ in range(3)] + [(TENANT_TWO_ID, *self.db.customer(TENANT_TWO_ID))]
        for _ in range(3):
            for tenant, wa_id, conv in people:
                self.db.tb(tenant, wa_id, conv, self.db.event(tenant))
        self.db.reset()
        for tenant, wa_id, conv in people:
            self.assertEqual(self.db.all("select tenant_id::text, fallback_event_count, customer_ack_count"
                                         " from public.handover_requests where wa_id = %s", (wa_id,)),
                             [(tenant, 3, 1)])


class IsolationTests(_DbTest):
    def test_kx1_ack_message_of_another_tenant_refused(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        _, conv2 = self.db.customer(TENANT_TWO_ID)
        foreign = self.db.intent(conv2, tenant_id=TENANT_TWO_ID)
        error = self.db.fails(lambda: self.db.ack(hid, foreign))
        self.assertIsNotNone(error)
        self.assertIn(_sqlstate(error), ("23514", "23503"), str(error))

    def test_kx3_backend_of_tenant_a_cannot_touch_tenant_b(self):
        wa_id, conv = self.db.customer(TENANT_TWO_ID)
        hid = self.db.episode(wa_id, conv, tenant_id=TENANT_TWO_ID)
        self.db.as_backend(TENANT_ONE_ID)
        self.assertEqual(self.db.run("update public.handover_requests set fallback_event_count = fallback_event_count + 1,"
                                     " last_fallback_at = clock_timestamp() where id = %s", (hid,)), 0)
        self.db.as_backend(None)
        self.assertEqual(self.db.run("update public.handover_requests set fallback_event_count = fallback_event_count + 1,"
                                     " last_fallback_at = clock_timestamp() where id = %s", (hid,)), 0)
        self.assertEqual(self.db.row(hid)["fallback_event_count"], 1)

    def test_kx7_search_path_shadowing_has_no_effect(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        fake = str(uuid.uuid4())
        self.db.reset()
        self.db.run("create temp table messages (id uuid, tenant_id uuid, conversation_id uuid, direction text,"
                    " dispatch_seq bigint, dispatch_state text, send_policy text, source_event_id uuid,"
                    " body_text text, created_at timestamptz) on commit drop")
        self.db.run("insert into pg_temp.messages values (%s, %s, %s, 'outbound', 1, 'pending', 'any_mode', %s, %s, now())",
                    (fake, TENANT_ONE_ID, conv, str(uuid.uuid4()), APPROVED))
        self.db.run("create function pg_temp.fallback_acknowledgement_text() returns text language sql"
                    " as $f$ select 'shadow'::text $f$")
        error = self.db.fails("update public.handover_requests set customer_ack_count = 1,"
                              " last_customer_ack_message_id = %s, last_customer_ack_at = now() where id = %s",
                              (fake, hid))
        self.assertIsNotNone(error)  # the real public.messages has no such row (K5 or the FK)
        self.assertIn(_sqlstate(error), ("23514", "23503"), str(error))
        # The approved text still comes from app., not pg_temp.
        mid = self.db.intent(conv)
        self.assertEqual(self.db.ack(hid, mid), 1)

    def test_k47_1_ledger_update_while_the_0047_claim_is_held(self):
        wa_id, conv = self.db.customer()
        hid = self.db.episode(wa_id, conv)
        self.db.as_backend(TENANT_ONE_ID)
        token = str(uuid.uuid4())
        self.assertEqual(self.db.run(
            "update public.handover_requests set status = 'notifying', notify_claim_token = %s,"
            " notify_claim_generation = notify_claim_generation + 1,"
            " notify_claim_expires_at = clock_timestamp() + interval '60 seconds' where id = %s", (token, hid)), 1)
        mid = self.db.intent(conv)
        self.assertEqual(self.db.ack(hid, mid), 1)
        self.assertEqual(self.db.add_event(hid), 1)
        row = self.db.row(hid)
        self.assertEqual((row["status"], str(row["notify_claim_token"]), row["customer_ack_count"],
                          row["fallback_event_count"]), ("notifying", token, 1, 2))


# =====================================================================================
# Concurrency (committed fixtures; O10c, O12 + K-S1 with two workers, O18d)
# =====================================================================================
class ConcurrencyTests(SaasDatabaseTestCase):
    def setUp(self):
        self.admin = _Db()
        self.admin.conn.autocommit = True
        self.wa_ids: list[str] = []

    def tearDown(self):
        for wa_id in self.wa_ids:
            self.admin.run("delete from public.handover_requests where wa_id = %s", (wa_id,))
            self.admin.run("delete from public.customers where wa_id = %s", (wa_id,))
        self.admin.conn.close()

    def _customer(self):
        wa_id, conv = self.admin.customer()
        self.wa_ids.append(wa_id)
        return wa_id, conv

    def _events(self, n):
        return [self.admin.event() for _ in range(n)]

    def _worker(self, events, wa_id, conv, results, barrier):
        db = _Db()
        try:
            barrier.wait()
            for event in events:
                for _attempt in range(5):
                    try:
                        results.append(db.tb(TENANT_ONE_ID, wa_id, conv, event)[1])
                        db.conn.commit()
                        break
                    except errors.UniqueViolation:
                        db.conn.rollback()
                        results.append("retry")
        finally:
            db.conn.rollback()
            db.conn.close()

    def test_o12_ks1_two_workers_one_customer_one_ack(self):
        wa_id, conv = self._customer()
        events = self._events(20)
        results: list = []
        barrier = threading.Barrier(2)
        threads = [threading.Thread(target=self._worker, args=(events[i::2], wa_id, conv, results, barrier))
                   for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        acks = [r for r in results if r not in (None, "retry")]
        self.assertEqual(len(acks), 1, results)
        self.assertEqual(self.admin.all("select fallback_event_count, customer_ack_count from public.handover_requests"
                                        " where wa_id = %s", (wa_id,)), [(20, 1)])

    def test_o10c_racing_inserts_with_different_keys_leave_one_open_episode(self):
        wa_id, conv = self._customer()
        outcomes: list = []
        barrier = threading.Barrier(2)

        def insert(key):
            db = _Db()
            try:
                barrier.wait()
                db.as_backend(TENANT_ONE_ID)
                db.run("insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key,"
                       " dedupe_key, reason, notify_by_worker, fallback_event_count, last_fallback_at)"
                       " values (%s, %s, 'x', %s, %s, %s, true, 1, clock_timestamp())",
                       (TENANT_ONE_ID, wa_id, key, "dk-" + uuid.uuid4().hex, FALLBACK))
                db.conn.commit()
                outcomes.append("ok")
            except errors.UniqueViolation:
                db.conn.rollback()
                outcomes.append("23505")
            finally:
                db.conn.close()

        threads = [threading.Thread(target=insert, args=(k,)) for k in ("fb-a", "fb-b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sorted(outcomes), ["23505", "ok"])
        self.assertEqual(self.admin.one("select count(*) from public.handover_requests where wa_id = %s", (wa_id,))[0], 1)

    def test_o18d_concurrent_reason_changes_are_both_refused(self):
        wa_id, conv = self._customer()
        ids = []
        for key in ("cake-a", "cake-b"):
            ids.append(self.admin.episode(wa_id, conv, reason="unlisted_product", product_key=key, as_backend=False))
        outcomes: list = []
        barrier = threading.Barrier(2)

        def change(hid):
            db = _Db()
            try:
                barrier.wait()
                db.as_backend(TENANT_ONE_ID)
                db.run("update public.handover_requests set reason = %s where id = %s", (FALLBACK, hid))
                db.conn.commit()
                outcomes.append("ok")
            except errors.Error as e:
                db.conn.rollback()
                outcomes.append(_sqlstate(e))
            finally:
                db.conn.close()

        threads = [threading.Thread(target=change, args=(h,)) for h in ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(outcomes, ["23514", "23514"])


if __name__ == "__main__":
    unittest.main()
