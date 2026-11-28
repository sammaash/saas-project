"""Migration 0050: database FIFO enforcement (H1 head-only claims; H2.2-H2.4 counter-bound allocation).

Normative basis: STAGE4_0050_G3/0050_ADVERSARIAL_TEST_SPEC.md (G01-G41) with plan amendments 01/02.
The suite runs on the full migration chain (0001-0050). Legend: H1-R = 23514 'dispatch_head:',
H2-R = 23514 'dispatch_allocation:'.

Coverage map (spec id -> test):
  G01/G02/G05 head order; G03/G09 uncertain head blocks; G06/G31 reconciliation and suppression
  unblock; G07/G08/G29 cross-table ordering at every delivery stage; G10 other conversation and
  tenant; G11 legacy rows; G04/G36 stale writes; G12/G17/G18 caller-chosen sequences; G15
  last-allocated semantics; G19/G21 counter jump/decrease/reset/odd insert; G20/G24 double
  increment and batch order; G22 (= 0046 P5, unchanged); G23 two allocations in one transaction;
  G26 rollback; G27 cross-tenant; G28 direct-SQL claim as app_backend; G30 H1.2 one-in-flight;
  G34 RLS-visibility invariant; G35 expiry sweep; G38 EPA; G41a-c consumed-at-commit;
  I50-1 owner erasure of the latest intent does not block the conversation;
  concurrency: G01 (two connections), G13 (6 compliant workers), G14 (6 defective workers),
  G25 (8 concurrent writers x 20), G37 (messages and deliveries interleaved, mixed workers).
  Not here: G16 mutation probe, G32 pre-checks and G39 migration path are in
  test_migration_0050_path.py; G33 worker classification needs the separately authorised worker
  change; G40 is the full-suite run.
"""
from __future__ import annotations

import random
import re
import threading
import time
import unittest
import uuid
from pathlib import Path

from psycopg import errors

try:
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
    )
    from .test_s6_dispatch_schema import _claim, _Db, _DbTest
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
    )
    from test_s6_dispatch_schema import _claim, _Db, _DbTest  # type: ignore[no-redef]

from platform_admin.services import dispatch_engine
from saas import dispatch_intents

MIGRATION = (
    Path(__file__).resolve().parents[1] / "db" / "migrations" / "0050_dispatch_fifo_head_and_counter_guards.sql"
)
FUNCTIONS = ("app.enforce_dispatch_head()", "app.enforce_dispatch_allocation()",
             "app.enforce_dispatch_counter_step()", "app.enforce_dispatch_counter_consumed()")
H1 = "dispatch_head: H1.1"
H12 = "dispatch_head: H1.2"
H22 = "dispatch_allocation: H2.2"
H23 = "dispatch_allocation: H2.3"
H24 = "dispatch_allocation: H2.4"


def _code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


def _body(code: str, fn: str) -> str:
    body = code[code.index(f"function {fn}"):]
    return body[: body.index("$$;")]


# =====================================================================================
# Static checks on the migration file
# =====================================================================================
class Migration0050FileTests(unittest.TestCase):
    def test_additive_only(self):
        code = _code(MIGRATION).lower()
        for forbidden in ("drop table", "drop column", "drop function", "drop policy", "drop constraint",
                          "truncate", "delete from", "update public.", "insert into", "alter table", "grant "):
            self.assertNotIn(forbidden, code)
        self.assertEqual(sorted(re.findall(r"drop trigger if exists (\w+)", code)),
                         sorted(["messages_dispatch_head_guard", "quotation_deliveries_dispatch_head_guard",
                                 "dispatch_allocations_counter_guard", "conversation_dispatch_step_guard",
                                 "conversation_dispatch_consumed_at_commit"]))

    def test_every_guard_refusal_is_23514_with_its_prefix(self):
        code = _code(MIGRATION)
        prefixes = {"app.enforce_dispatch_head()": "dispatch_head: H1",
                    "app.enforce_dispatch_allocation()": "dispatch_allocation: H2.2",
                    "app.enforce_dispatch_counter_step()": "dispatch_allocation: H2.3",
                    "app.enforce_dispatch_counter_consumed()": "dispatch_allocation: H2.4"}
        for fn, prefix in prefixes.items():
            raises = re.findall(r"raise exception using errcode = '(\d+)',\s+message = ([^;]*);", _body(code, fn))
            self.assertTrue(raises, fn)
            for errcode, message in raises:
                self.assertEqual(errcode, "23514", (fn, message))
                self.assertIn(prefix, message, fn)

    def test_guards_are_invoker_with_pinned_search_path_and_qualified_relations(self):
        code = _code(MIGRATION)
        for fn in FUNCTIONS:
            body = _body(code, fn)
            self.assertIn("security invoker", body, fn)
            self.assertIn("set search_path = pg_catalog, pg_temp", body, fn)
            for table in re.findall(r"(?<!distinct )\b(?:from|join)\s+([\w.]+)", body):
                self.assertTrue(table.startswith("public.") or table == "unnest", (fn, table))


# =====================================================================================
# Shared fixture helpers
# =====================================================================================
class _G(_DbTest):
    def msg(self, conv=None, tenant_id=TENANT_ONE_ID, **kw):
        return self.db.message(conv or self.conv, tenant_id=tenant_id, policy="any_mode", **kw)[0]

    def dlv(self, conv=None, **kw):
        return self.db.delivery(conv or self.conv, policy="any_mode", **kw)[0]

    def claim(self, table, row_id, state):
        """Try a claim; return the database error, or None and KEEP the claim (unlike _Db.fails)."""
        self.db.run("savepoint g_claim")
        try:
            _claim(self.db, table, row_id, state)
        except errors.Error as error:
            self.db.run("rollback to savepoint g_claim")
            return error
        self.db.run("release savepoint g_claim")
        return None

    def rows(self, sql, params=()):
        self.db.run(sql, params)
        return self.db.cur.rowcount

    def claim_msg(self, mid):
        return self.claim("messages", mid, "dispatched")

    def sent(self, table, row_id):
        self.db.run(f"update public.{table} set dispatch_state = 'sent', provider_message_id = %s,"
                    " claim_token = null, claim_expires_at = null where id = %s",
                    ("wamid." + uuid.uuid4().hex, row_id))

    def uploaded(self, did):
        self.db.run("update public.quotation_deliveries set dispatch_state = 'uploaded', media_id = %s,"
                    " uploaded_at = clock_timestamp(), claim_token = null, claim_expires_at = null where id = %s",
                    ("media." + uuid.uuid4().hex, did))

    def uncertain_msg(self, mid):
        self.db.run("update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
                    " claim_token = null, claim_expires_at = null where id = %s", (mid,))

    def seq_of(self, table, row_id):
        return self.db.one(f"select dispatch_seq from public.{table} where id = %s", (row_id,))[0]

    def counter(self, conv=None, tenant_id=TENANT_ONE_ID):
        row = self.db.one("select next_dispatch_seq from public.conversation_dispatch"
                          " where tenant_id = %s and conversation_id = %s", (tenant_id, conv or self.conv))
        return None if row is None else row[0]

    def reconcile_suppressed(self, mid, conv=None):
        """Owner's audited exit uncertain -> suppressed (0046 reconciliation path)."""
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        audit = str(self.db.one(
            "insert into public.dispatch_reconciliation_events (tenant_id, conversation_id, source_kind, source_id,"
            " dispatch_seq, from_state, from_stage, to_state, actor_user_id, actor_role, reason_code, evidence)"
            " values (%s, %s, 'message', %s, %s, 'uncertain', 'send', 'suppressed', %s, 'owner',"
            "         'message_no_longer_needed', '{}'::jsonb) returning id",
            (TENANT_ONE_ID, conv or self.conv, mid, self.seq_of("messages", mid), TENANT_ONE_OWNER_USER_ID))[0])
        self.db.run("update public.messages set dispatch_state = 'suppressed', uncertain_stage = null,"
                    " last_reconciliation_event_id = %s where id = %s", (audit, mid))
        self.db.run("reset role")

    def raw_register(self, kind, conv, seq, source_id, tenant_id=TENANT_ONE_ID):
        return self.db.fails(lambda: self.db.register(kind, tenant_id, conv, seq, source_id))

    def raw_message(self, conv, seq):
        """An unregistered sequenced message with a caller-chosen sequence (no counter step)."""
        return self.db.message(conv, seq=seq, register=False, policy="any_mode")[0]


# =====================================================================================
# Structure
# =====================================================================================
class StructureTests(_G):
    def test_g38_functions_are_executable_by_the_owner_only(self):
        for fn in FUNCTIONS:
            with self.subTest(fn=fn):
                grantees = self.db.one(
                    "select coalesce(array_agg(coalesce(g.rolname, 'PUBLIC')) filter"
                    "        (where x.grantee <> p.proowner), '{}') from pg_proc p"
                    " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
                    " left join pg_roles g on g.oid = x.grantee"
                    " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE'", (fn,))[0]
                self.assertEqual(grantees, [])
                self.assertEqual(self.db.one("select prosecdef from pg_proc where oid = %s::regprocedure",
                                             (fn,))[0], False)

    def test_trigger_catalogue(self):
        rows = {r[1]: r for r in self.db.cur.execute(
            "select tgrelid::regclass::text, tgname, tgenabled, tgdeferrable, tginitdeferred,"
            " tgfoid::regprocedure::text, tgtype from pg_trigger where tgname in"
            " ('messages_dispatch_head_guard', 'quotation_deliveries_dispatch_head_guard',"
            "  'dispatch_allocations_counter_guard', 'conversation_dispatch_step_guard',"
            "  'conversation_dispatch_consumed_at_commit')").fetchall()}
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(r[2] == "O" for r in rows.values()))
        self.assertEqual(rows["conversation_dispatch_consumed_at_commit"][3:5], (True, True))
        self.assertEqual(rows["messages_dispatch_head_guard"][0].split(".")[-1], "messages")
        self.assertEqual(rows["quotation_deliveries_dispatch_head_guard"][5], "app.enforce_dispatch_head()")

    def test_app_backend_privileges_unchanged(self):
        def has(table, priv):
            return self.db.one("select has_table_privilege('app_backend', %s, %s)", (table, priv))[0]
        self.assertEqual([has("public.conversation_dispatch", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")],
                         [True, True, True, False])
        self.assertEqual([has("public.dispatch_allocations", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")],
                         [True, True, False, False])

    def test_g34_rls_visibility_invariant(self):
        """Every policy that can apply to app_backend on the guarded tables is tenant-keyed only."""
        rows = self.db.cur.execute(
            "select polrelid::regclass::text, polname, polpermissive, pg_get_expr(polqual, polrelid)"
            " from pg_policy where polrelid in ('public.messages'::regclass,"
            " 'public.quotation_deliveries'::regclass, 'public.conversation_dispatch'::regclass,"
            " 'public.dispatch_allocations'::regclass) and polcmd in ('r', '*')"
            " and exists (select 1 from unnest(polroles) r where r = 0 or pg_has_role('app_backend', r, 'MEMBER'))"
        ).fetchall()
        self.assertGreaterEqual(len(rows), 4)
        for table, name, permissive, qual in rows:
            self.assertTrue(permissive, name)
            self.assertEqual(qual, "(tenant_id = app.current_tenant_id())", name)

    def test_counter_column_documents_last_allocated(self):
        comment = self.db.one("select col_description('public.conversation_dispatch'::regclass, attnum)"
                              " from pg_attribute where attrelid = 'public.conversation_dispatch'::regclass"
                              " and attname = 'next_dispatch_seq'")[0]
        self.assertIn("LAST ALLOCATED", comment)


# =====================================================================================
# H1: head-only claims
# =====================================================================================
class HeadTests(_G):
    def test_g01_g02_g05_claims_follow_sequence_order(self):
        m1, m2 = self.msg(), self.msg()
        self.assertFails(self.claim_msg(m2), "23514", H1)
        self.assertSucceeds(self.claim_msg(m1))
        self.assertFails(self.claim_msg(m2), "23514", H1)          # head claimed, not yet sent
        self.sent("messages", m1)
        self.assertSucceeds(self.claim_msg(m2))

    def test_g03_g09_uncertain_head_blocks_until_audited_exit(self):
        m1, m2 = self.msg(), self.msg()
        _claim(self.db, "messages", m1, "dispatched")
        self.uncertain_msg(m1)
        error = self.claim_msg(m2)
        self.assertFails(error, "23514", H1)
        self.assertIn("(uncertain)", str(error))
        self.reconcile_suppressed(m1)                                # G06
        self.assertSucceeds(self.claim_msg(m2))

    def test_g35_expiry_sweep_keeps_the_head_blocking(self):
        m1, m2 = self.msg(), self.msg()
        _claim(self.db, "messages", m1, "dispatched")
        self.db.run("update public.messages set claim_expires_at = clock_timestamp() - interval '1 second'"
                    " where id = %s", (m1,))
        self.assertGreaterEqual(dispatch_engine.expire_claims(self.db.cur, tenant_id=TENANT_ONE_ID), 1)
        self.assertEqual(self.db.one("select dispatch_state from public.messages where id = %s", (m1,))[0],
                         "uncertain")
        self.assertFails(self.claim_msg(m2), "23514", H1)

    def test_g07_g29_delivery_ahead_of_message_blocks_at_every_stage(self):
        d1 = self.dlv()
        m2 = self.msg()
        self.assertFails(self.claim_msg(m2), "23514", H1)                        # pending
        self.assertSucceeds(self.claim("quotation_deliveries", d1, "upload_dispatched"))
        self.assertFails(self.claim_msg(m2), "23514", H1)                        # upload_dispatched
        self.uploaded(d1)
        self.assertFails(self.claim_msg(m2), "23514", H1)                        # uploaded (G29)
        self.assertSucceeds(self.claim("quotation_deliveries", d1, "document_dispatched"))
        self.assertFails(self.claim_msg(m2), "23514", H1)                        # document_dispatched
        self.sent("quotation_deliveries", d1)
        self.assertSucceeds(self.claim_msg(m2))

    def test_g07_uncertain_delivery_blocks(self):
        d1 = self.dlv()
        m2 = self.msg()
        _claim(self.db, "quotation_deliveries", d1, "upload_dispatched")
        self.db.run("update public.quotation_deliveries set dispatch_state = 'uncertain', uncertain_stage = 'upload',"
                    " claim_token = null, claim_expires_at = null where id = %s", (d1,))
        self.assertFails(self.claim_msg(m2), "23514", H1)

    def test_g08_message_ahead_of_delivery_blocks_the_upload(self):
        m1 = self.msg()
        d2 = self.dlv()
        self.assertFails(self.claim("quotation_deliveries", d2, "upload_dispatched"), "23514", H1)
        _claim(self.db, "messages", m1, "dispatched")
        self.assertFails(self.claim("quotation_deliveries", d2, "upload_dispatched"), "23514", H1)
        self.sent("messages", m1)
        self.assertSucceeds(self.claim("quotation_deliveries", d2, "upload_dispatched"))

    def test_g10_other_conversation_and_tenant_unaffected(self):
        self.msg()
        blocked = self.msg()
        other_conv = self.db.conversation()
        other_tenant_conv = self.db.conversation(TENANT_TWO_ID)
        self.assertFails(self.claim_msg(blocked), "23514", H1)
        self.assertSucceeds(self.claim_msg(self.msg(other_conv)))
        self.assertSucceeds(self.claim_msg(self.msg(other_tenant_conv, tenant_id=TENANT_TWO_ID)))

    def test_g11_legacy_rows_neither_block_nor_are_evaluated(self):
        legacy = self.db.legacy_message(self.conv)
        self.db.delivery(self.conv, seq=None)
        m1 = self.msg()
        self.assertSucceeds(self.claim_msg(m1))
        self.assertSucceeds(self.db.fails(
            "update public.messages set delivery_status = 'sent', provider_message_id = 'wamid.legacy'"
            " where id = %s", (legacy,)))

    def test_g04_g36_stale_writes_are_fenced_by_0046_not_h1(self):
        m1, m2 = self.msg(), self.msg()
        _claim(self.db, "messages", m1, "dispatched")
        old_token = self.db.one("select claim_token from public.messages where id = %s", (m1,))[0]
        self.db.run("update public.messages set claim_expires_at = clock_timestamp() - interval '1 second'"
                    " where id = %s", (m1,))
        dispatch_engine.expire_claims(self.db.cur, tenant_id=TENANT_ONE_ID)
        self.assertEqual(self.rows(
            "update public.messages set dispatch_state = 'sent', provider_message_id = 'wamid.late',"
            " claim_token = null where id = %s and claim_token = %s and dispatch_state = 'dispatched'",
            (m1, old_token)), 0)
        self.assertFails(self.claim_msg(m2), "23514", H1)      # the expired head is uncertain and still blocks

    def test_g31_suppressing_the_head_unblocks_the_next(self):
        # 0051 (C-6): pending -> suppressed carries a reason; m1 is ai_active_only, m2 any_mode.
        m1 = self.db.message(self.conv, policy="ai_active_only")[0]
        m2 = self.msg()
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (self.conv,))
        self.db.run("update public.messages set dispatch_state = 'suppressed', suppression_reason = 'mode_ineligible'"
                    " where id = %s", (m1,))
        self.assertSucceeds(self.claim_msg(m2))

    def test_g31_claim_head_mode_suppression_releases_the_head(self):
        conv = self.db.conversation()
        m1 = self.db.message(conv, policy="ai_active_only")[0]
        m2 = self.db.message(conv, policy="any_mode")[0]
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (conv,))
        claim = dispatch_engine.claim_head(self.db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=30)
        self.assertIsNotNone(claim)
        self.assertEqual(str(claim.source_id), m2)
        self.assertEqual(self.db.one("select dispatch_state from public.messages where id = %s", (m1,))[0],
                         "suppressed")

    def test_g28_direct_sql_claim_of_a_non_head_as_app_backend(self):
        self.msg()
        m2 = self.msg()
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.claim_msg(m2), "23514", H1)
        self.db.run("reset role")

    def test_g30_h12_second_in_flight_is_refused(self):
        m1, m2 = self.msg(), self.msg()
        # Simulate pre-existing inconsistent data: the owner claims seq 2 with H1 disabled.
        self.db.run("set local session_replication_role = replica")   # bypasses ordinary triggers
        _claim(self.db, "messages", m2, "dispatched")
        self.db.run("set local session_replication_role = origin")
        self.assertFails(self.claim_msg(m1), "23514", H12)

    def test_h12_self_exclusion_is_kind_aware(self):
        """Review R2-2: a claimed MESSAGE that shares its id with the DELIVERY being claimed still blocks."""
        d1 = self.dlv()                                                     # seq 1, pending
        seq = self.db.next_seq(self.conv)                                   # seq 2
        self.db.run("insert into public.messages (id, tenant_id, channel_id, conversation_id, direction,"
                    " sender_type, message_type, body_text, dispatch_seq, dispatch_state, send_policy)"
                    " values (%s, %s, %s, %s, 'outbound', 'assistant', 'text', 'x', %s, 'pending', 'any_mode')",
                    (d1, TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, self.conv, seq))
        self.db.register("message", TENANT_ONE_ID, self.conv, seq, d1)
        self.db.run("set local session_replication_role = replica")        # inconsistent pre-existing claim
        _claim(self.db, "messages", d1, "dispatched")
        self.db.run("set local session_replication_role = origin")
        self.assertFails(self.claim("quotation_deliveries", d1, "upload_dispatched"), "23514", H12)

    def test_outcome_and_fencing_writes_never_fire_h1_refusals(self):
        m1, m2 = self.msg(), self.msg()
        _claim(self.db, "messages", m1, "dispatched")
        self.assertSucceeds(self.db.fails("update public.messages set claim_expires_at = claim_expires_at"
                                          " + interval '1 minute' where id = %s", (m1,)))
        self.sent("messages", m1)                       # outcome write: not a claim, never refused
        self.assertSucceeds(self.claim_msg(m2))
        self.assertSucceeds(self.db.fails("update public.messages set dispatch_state = 'failed',"
                                          " claim_token = null, claim_expires_at = null where id = %s", (m2,)))


# =====================================================================================
# H2: strict counter-bound allocation
# =====================================================================================
class AllocationTests(_G):
    def test_g15_counter_holds_the_last_allocated_sequence(self):
        conv = self.db.conversation()
        a = dispatch_intents.allocate_message(self.db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                                              conversation_id=conv, body_text="a", send_policy="any_mode")
        self.assertEqual((self.seq_of("messages", a), self.counter(conv)), (1, 1))
        b = dispatch_intents.allocate_message(self.db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                                              conversation_id=conv, body_text="b", send_policy="any_mode")
        self.assertEqual((self.seq_of("messages", b), self.counter(conv)), (2, 2))
        self.assertSucceeds(self.db.fails("set constraints all immediate"))

    def test_g17_caller_injected_sequence_above_the_counter(self):
        self.msg()                                   # counter 1
        mid = self.raw_message(self.conv, 4)
        self.assertFails(self.raw_register("message", self.conv, 4, mid), "23514", H22)

    def test_g12_g18_caller_injected_sequence_below_the_counter(self):
        self.msg(), self.msg(), self.msg()           # counter 3
        self.db.run("delete from public.messages where conversation_id = %s and dispatch_seq = 2", (self.conv,))
        mid = self.raw_message(self.conv, 2)         # reuse the freed number
        self.assertFails(self.raw_register("message", self.conv, 2, mid), "23514", H22)

    def test_g19_jump_ahead_by_bumping_the_counter(self):
        self.msg()
        for who in ("superuser", "backend"):
            with self.subTest(actor=who):
                if who == "backend":
                    self.db.as_backend(TENANT_ONE_ID)
                self.assertFails(self.db.fails(
                    "update public.conversation_dispatch set next_dispatch_seq = next_dispatch_seq + 5"
                    " where conversation_id = %s", (self.conv,)), "23514", H23)
                self.db.run("reset role")

    def test_g21_decrease_reset_and_odd_inserts_are_refused(self):
        self.msg(), self.msg()
        for value in (1, 0, 7):
            with self.subTest(update_to=value):
                self.assertFails(self.db.fails("update public.conversation_dispatch set next_dispatch_seq = %s"
                                               " where conversation_id = %s", (value, self.conv)), "23514", H23)
        conv = self.db.conversation()
        for value in (0, 2, 7):
            with self.subTest(insert=value):
                self.assertFails(self.db.fails("insert into public.conversation_dispatch (tenant_id, conversation_id,"
                                               " next_dispatch_seq) values (%s, %s, %s)",
                                               (TENANT_ONE_ID, conv, value)), "23514", H23)

    def test_counter_identity_is_immutable_and_touch_only_updates_pass(self):
        self.msg()
        other = self.db.conversation()
        self.assertFails(self.db.fails("update public.conversation_dispatch set conversation_id = %s"
                                       " where conversation_id = %s", (other, self.conv)), "23514", H23)
        self.assertSucceeds(self.db.fails("update public.conversation_dispatch set updated_at = now()"
                                          " where conversation_id = %s", (self.conv,)))

    def test_g20_double_increment_single_registration_refused_at_commit(self):
        def scenario():
            seq = self.db.next_seq(self.conv)
            seq2 = self.db.next_seq(self.conv)
            mid = self.raw_message(self.conv, seq2)
            self.db.register("message", TENANT_ONE_ID, self.conv, seq2, mid)
            assert (seq, seq2) == (1, 2)
        self.assertFails(self.db.commits(scenario), "23514", H24)

    def test_g24_batch_order_is_refused_at_the_first_registration(self):
        def scenario():
            s1, s2 = self.db.next_seq(self.conv), self.db.next_seq(self.conv)
            m1, m2 = self.raw_message(self.conv, s1), self.raw_message(self.conv, s2)
            self.db.register("message", TENANT_ONE_ID, self.conv, s1, m1)
            self.db.register("message", TENANT_ONE_ID, self.conv, s2, m2)
        self.assertFails(self.db.commits(scenario), "23514", H22)

    def test_g23_two_compliant_allocations_in_one_transaction(self):
        def scenario():
            self.assertEqual([self.db.message(self.conv)[1], self.db.delivery(self.conv)[1]], [1, 2])
        self.assertSucceeds(self.db.commits(scenario))

    def test_g26_rollback_reverts_counter_intent_and_registry_together(self):
        self.msg()
        try:
            with self.db.savepoint():
                self.msg()
                raise RuntimeError("abort")
        except RuntimeError:
            pass
        self.assertEqual(self.counter(), 1)
        mid = self.msg()
        self.assertEqual(self.seq_of("messages", mid), 2)
        self.assertSucceeds(self.db.fails("set constraints all immediate"))

    def test_g27_cross_tenant_allocation_and_counter_update(self):
        other_tenant_conv = self.db.conversation(TENANT_TWO_ID)
        self.db.message(other_tenant_conv, tenant_id=TENANT_TWO_ID)        # tenant two counter = 1
        mid = self.raw_message(self.conv, 1)
        self.db.as_backend(TENANT_ONE_ID)
        error = self.raw_register("message", other_tenant_conv, 1, mid, tenant_id=TENANT_TWO_ID)
        self.assertIsNotNone(error)
        self.assertIn(error.sqlstate, ("42501", "23514"))
        self.assertEqual(self.rows("update public.conversation_dispatch set next_dispatch_seq = next_dispatch_seq + 1"
                                     " where conversation_id = %s", (other_tenant_conv,)), 0)
        self.db.run("reset role")
        self.assertEqual(self.counter(other_tenant_conv, TENANT_TWO_ID), 1)

    def test_g41a_standalone_counter_insert_cannot_commit(self):
        conv = self.db.conversation()
        for who in ("superuser", "backend"):
            with self.subTest(actor=who):
                def scenario():
                    if who == "backend":
                        self.db.as_backend(TENANT_ONE_ID)
                    self.db.run("insert into public.conversation_dispatch (tenant_id, conversation_id,"
                                " next_dispatch_seq) values (%s, %s, 1)", (TENANT_ONE_ID, conv))
                self.assertFails(self.db.commits(scenario), "23514", H24)
                self.db.run("reset role")

    def test_g41b_standalone_step_cannot_commit(self):
        self.msg()
        for who in ("superuser", "backend"):
            with self.subTest(actor=who):
                def scenario():
                    if who == "backend":
                        self.db.as_backend(TENANT_ONE_ID)
                    self.db.run("update public.conversation_dispatch set next_dispatch_seq = next_dispatch_seq + 1"
                                " where conversation_id = %s", (self.conv,))
                self.assertFails(self.db.commits(scenario), "23514", H24)
                self.db.run("reset role")

    def test_g41c_message_and_delivery_allocation_commit_as_app_backend(self):
        def scenario():
            self.db.as_backend(TENANT_ONE_ID)
            dispatch_intents.allocate_message(self.db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                                              conversation_id=self.conv, body_text="x", send_policy="any_mode")
            self.db.run("reset role")
            self.dlv()
        self.assertSucceeds(self.db.commits(scenario))

    def test_r3_1_tenant_switch_before_commit_cannot_hide_an_unconsumed_step(self):
        """Review R3-1: H2.4 must not read RLS invisibility as deletion."""
        self.msg()
        self.db.run("set constraints all immediate")
        self.db.run("set constraints all deferred")

        def scenario():
            self.db.as_backend(TENANT_ONE_ID)
            self.db.run("update public.conversation_dispatch set next_dispatch_seq = next_dispatch_seq + 1"
                        " where conversation_id = %s", (self.conv,))
            self.db.run("select set_config('app.tenant_id', %s, true)", (str(TENANT_TWO_ID),))
        self.assertFails(self.db.commits(scenario), "23514", H24)
        self.db.run("reset role")

    def test_r3_1_conversation_deleted_in_the_allocating_transaction_is_refused(self):
        """Documented consequence of failing closed: erasure belongs in its own transaction."""
        def scenario():
            conv = self.db.conversation()
            self.msg(conv)
            self.db.run("delete from public.conversations where id = %s", (conv,))
        self.assertFails(self.db.commits(scenario), "23514", H24)

    def test_i50_1_owner_erasure_of_the_latest_intent_does_not_block_the_conversation(self):
        self.msg()
        latest = self.msg()                                   # counter 2
        # The allocation commits first (its commit-time checks run and pass), then the owner erases.
        self.db.run("set constraints all immediate")
        self.db.run("set constraints all deferred")
        self.db.run("delete from public.messages where id = %s", (latest,))   # cascades its registry row
        self.assertEqual(self.db.one("select count(*) from public.dispatch_allocations where message_id = %s",
                                     (latest,))[0], 0)
        nxt = self.msg()
        self.assertEqual(self.seq_of("messages", nxt), 3)
        self.assertSucceeds(self.db.fails("set constraints all immediate"))

    def test_i50_1_touch_only_update_after_erasure_commits(self):
        """Review R1-3: an unchanged-value update after erasure of the latest intent is not refused."""
        self.msg()
        latest = self.msg()
        self.db.run("set constraints all immediate")
        self.db.run("set constraints all deferred")
        self.db.run("delete from public.messages where id = %s", (latest,))
        for who in ("superuser", "backend"):
            with self.subTest(actor=who):
                def touch():
                    if who == "backend":
                        self.db.as_backend(TENANT_ONE_ID)
                    self.db.run("update public.conversation_dispatch set updated_at = now()"
                                " where conversation_id = %s", (self.conv,))
                self.assertSucceeds(self.db.commits(touch))
                self.db.run("reset role")


# =====================================================================================
# Concurrency (separate connections, committed fixtures)
# =====================================================================================
class ConcurrencyTests(SaasDatabaseTestCase):
    def setUp(self):
        self.admin = _Db()
        self.admin.conn.autocommit = True
        self.convs: list[str] = []

    def tearDown(self):
        for conv in self.convs:
            self.admin.run("with d as (delete from public.quotation_deliveries where conversation_id = %s"
                           " returning quotation_id) delete from public.quotations where id in"
                           " (select quotation_id from d)", (conv,))
            self.admin.run("delete from public.customers where id = (select customer_id from public.conversations"
                           " where id = %s)", (conv,))
        self.admin.conn.close()

    def _conv(self):
        conv = self.admin.conversation()
        self.convs.append(conv)
        return conv

    def _intents(self, conv, kinds):
        """Allocate in ONE transaction (in autocommit each statement would face H2.4 on its own)."""
        out = []
        with self.admin.conn.transaction():
            for kind in kinds:
                if kind == "m":
                    out.append(("messages",) + self.admin.message(conv, policy="any_mode"))
                else:
                    out.append(("quotation_deliveries",) + self.admin.delivery(conv, policy="any_mode"))
        return out

    def _backend(self):
        db = _Db()
        db.as_backend(TENANT_ONE_ID)
        return db

    def _sent_order(self, conv):
        return [r[0] for r in self.admin.cur.execute(
            "select seq from (select dispatch_seq as seq, provider_message_id from public.messages"
            "   where conversation_id = %s and dispatch_seq is not null"
            " union all select dispatch_seq, provider_message_id from public.quotation_deliveries"
            "   where conversation_id = %s and dispatch_seq is not null) s"
            " order by split_part(provider_message_id, '.', 2)::bigint", (conv, conv)).fetchall()]

    def _finish(self, db, table, row_id, state, clock):
        """Complete a claimed stage. Provider ids carry a global completion counter."""
        if table == "quotation_deliveries" and state == "upload_dispatched":
            db.run("update public.quotation_deliveries set dispatch_state = 'uploaded', media_id = %s,"
                   " uploaded_at = clock_timestamp(), claim_token = null, claim_expires_at = null where id = %s",
                   ("media." + uuid.uuid4().hex, row_id))
            return False
        db.run(f"update public.{table} set dispatch_state = 'sent', provider_message_id = %s,"
               " claim_token = null, claim_expires_at = null where id = %s", (f"wamid.{next(clock)}", row_id))
        return True

    def _run_workers(self, n, target, *args):
        barrier = threading.Barrier(n)
        errors_seen: list = []
        threads = [threading.Thread(target=target, args=(barrier, errors_seen) + args) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        self.assertFalse(any(t.is_alive() for t in threads), "worker did not finish")
        return errors_seen

    def test_g01_two_connections_claim_seq_1_and_2_at_once(self):
        conv = self._conv()
        (_, m1, _), (_, m2, _) = self._intents(conv, "mm")
        outcomes: dict = {}
        barrier = threading.Barrier(2)

        def claim(mid):
            db = self._backend()
            try:
                barrier.wait()
                _claim(db, "messages", mid, "dispatched")
                time.sleep(0.2)
                db.conn.commit()
                outcomes[mid] = "claimed"
            except errors.CheckViolation as e:
                db.conn.rollback()
                outcomes[mid] = str(e)
            finally:
                db.conn.close()
        threads = [threading.Thread(target=claim, args=(m,)) for m in (m1, m2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(outcomes[m1], "claimed")
        self.assertIn(H1, outcomes[m2])

    def _compliant(self, barrier, errors_seen, conv, total, clock, done):
        db = self._backend()
        try:
            barrier.wait()
            deadline = time.monotonic() + 60
            while len(done) < total and time.monotonic() < deadline:
                db.as_backend(TENANT_ONE_ID)                    # SET LOCAL ROLE ends at each commit
                try:
                    claim = dispatch_engine.claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv,
                                                       lease_s=30)
                    if claim is not None:
                        table = "messages" if claim.kind == "message" else "quotation_deliveries"
                        if self._finish(db, table, claim.source_id, claim.stage, clock):
                            done.append(claim.dispatch_seq)
                    db.conn.commit()
                except errors.Error as e:
                    db.conn.rollback()
                    errors_seen.append(str(e))
                time.sleep(random.random() / 200)
        finally:
            db.conn.rollback()
            db.conn.close()

    def test_g13_six_compliant_workers_eight_intents_zero_refusals(self):
        conv = self._conv()
        self._intents(conv, "m" * 8)
        clock, done = iter(range(1, 10_000)), []
        errors_seen = self._run_workers(6, self._compliant, conv, 8, clock, done)
        self.assertEqual(errors_seen, [])
        self.assertEqual(done, list(range(1, 9)))
        self.assertEqual(self._sent_order(conv), list(range(1, 9)))

    def test_g37_messages_and_deliveries_interleaved_under_contention(self):
        conv = self._conv()
        self._intents(conv, "mdmmdmdmmdmd")
        clock, done = iter(range(1, 10_000)), []
        errors_seen = self._run_workers(6, self._compliant, conv, 12, clock, done)
        self.assertEqual(errors_seen, [])
        self.assertEqual(self._sent_order(conv), list(range(1, 13)))

    def _defective(self, barrier, errors_seen, conv, total, clock, done, refusals):
        db = self._backend()
        try:
            barrier.wait()
            deadline = time.monotonic() + 60
            while len(done) < total and time.monotonic() < deadline:
                db.as_backend(TENANT_ONE_ID)                    # SET LOCAL ROLE ends at each commit
                rows = db.cur.execute(
                    "select 'messages', id, dispatch_state from public.messages where conversation_id = %s"
                    " and dispatch_state = 'pending' union all"
                    " select 'quotation_deliveries', id, dispatch_state from public.quotation_deliveries"
                    " where conversation_id = %s and dispatch_state in ('pending', 'uploaded')",
                    (conv, conv)).fetchall()
                db.conn.commit()
                if not rows:
                    time.sleep(0.005)
                    continue
                table, row_id, state = random.choice(rows)
                target = {"messages": "dispatched", "pending": "upload_dispatched",
                          "uploaded": "document_dispatched"}[table if table == "messages" else state]
                try:
                    db.run(f"update public.{table} set dispatch_state = %s, claim_token = gen_random_uuid(),"
                           " claim_generation = claim_generation + 1,"
                           " claim_expires_at = clock_timestamp() + interval '1 minute',"
                           " dispatched_at = clock_timestamp() where id = %s and dispatch_state = %s",
                           (target, row_id, state))
                    if db.cur.rowcount == 1:
                        seq = db.one(f"select dispatch_seq from public.{table} where id = %s", (row_id,))[0]
                        if self._finish(db, table, row_id, target, clock):
                            done.append(seq)
                    db.conn.commit()
                except errors.CheckViolation as e:
                    db.conn.rollback()
                    (refusals if "dispatch_head:" in str(e) else errors_seen).append(str(e))
                except errors.Error as e:
                    db.conn.rollback()
                    errors_seen.append(str(e))
        finally:
            db.conn.rollback()
            db.conn.close()

    def test_g14_six_defective_workers_still_deliver_in_order(self):
        conv = self._conv()
        self._intents(conv, "mmdmmmdm")
        clock, done, refusals = iter(range(1, 10_000)), [], []
        errors_seen = self._run_workers(6, self._defective, conv, 8, clock, done, refusals)
        self.assertEqual(errors_seen, [])
        self.assertEqual(done, list(range(1, 9)))
        self.assertEqual(self._sent_order(conv), list(range(1, 9)))
        self.assertGreater(len(refusals), 0, "the defective workers were never refused (test did not race)")
        print(f"\nG14: {len(refusals)} H1 refusals, all retried")

    def test_g25_eight_concurrent_writers_twenty_rounds(self):
        dbs = [self._backend() for _ in range(8)]
        try:
            for round_no in range(20):
                conv = self._conv()
                barrier = threading.Barrier(8)
                failures: list = []

                def write(db, i):
                    try:
                        if i % 2:                       # messages through the real helper, as app_backend
                            db.as_backend(TENANT_ONE_ID)
                        barrier.wait()
                        if i % 2:
                            dispatch_intents.allocate_message(
                                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                                conversation_id=conv, body_text=f"w{i}", send_policy="any_mode")
                        else:                           # deliveries through the fixture, as the owner
                            db.delivery(conv, policy="any_mode")
                        db.conn.commit()
                    except errors.Error as e:
                        db.conn.rollback()
                        failures.append(str(e))
                threads = [threading.Thread(target=write, args=(dbs[i], i)) for i in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(60)
                self.assertEqual(failures, [], f"round {round_no}")
                seqs = sorted(r[0] for r in self.admin.cur.execute(
                    "select dispatch_seq from public.dispatch_allocations where conversation_id = %s",
                    (conv,)).fetchall())
                self.assertEqual(seqs, list(range(1, 9)), f"round {round_no}")
                self.assertEqual(self.admin.one("select next_dispatch_seq from public.conversation_dispatch"
                                                " where conversation_id = %s", (conv,))[0], 8)
        finally:
            for db in dbs:
                db.conn.rollback()
                db.conn.close()


if __name__ == "__main__":
    unittest.main()
