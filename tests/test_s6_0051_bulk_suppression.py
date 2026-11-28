"""S6 migration 0051: owner-only, audited bulk suppression of pending AI replies (BSM).

Normative basis: STAGE5_0051_BSM/0051_IMPLEMENTATION_PLAN.md (C-1..C-6), amendments 01 and 02
(owner-only preview, ACL matrix B30, search_path B31) and the owner decisions of 27 Nov 2026
(OD-Q2-2 1000 rows + 'SUPPRESS <n>'; OD-Q2-3/C-2 AI replies only; OD-Q2-4 preview token;
OD-Q2-5 preview owner-only). Test ids follow 0051_ADVERSARIAL_TEST_SPEC.md (B01-B31, X51-H1..H4).

Every database test runs in one rolled-back transaction (``_Db`` from the 0046 suite), except
``ConcurrencyTests`` (B14), which commits on several connections and cleans up after itself.
"""
from __future__ import annotations

import hashlib
import re
import threading
import unittest
import uuid
from pathlib import Path

from psycopg import errors

try:
    from .saas_test_support import (
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_ONE_STAFF_USER_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
    )
    from .test_s6_dispatch_schema import CHANNELS, _claim, _Db, _DbTest
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_ONE_STAFF_USER_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
    )
    from test_s6_dispatch_schema import CHANNELS, _claim, _Db, _DbTest  # type: ignore[no-redef]

from platform_admin.services import dispatch_engine

MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "0051_owner_bulk_suppression.sql"
OWNER = TENANT_ONE_OWNER_USER_ID
STAFF = TENANT_ONE_STAFF_USER_ID
API_FUNCTIONS = ("app.bulk_suppression_preview(uuid[],timestamp with time zone)",
                 "app.bulk_suppress_pending(uuid,text,text,text)")
HELPERS = ("app.require_bulk_suppression_owner()",
           "app.bulk_suppression_scope_digest(uuid,uuid[],timestamp with time zone)")
TRIGGER_FUNCTIONS = ("app.enforce_suppression_preview_insert()", "app.enforce_suppression_batch_insert()",
                     "app.reject_suppression_audit_change()", "app.enforce_message_suppression()",
                     "app.verify_suppression_batch_at_commit()")
ALL_FUNCTIONS = API_FUNCTIONS + HELPERS + TRIGGER_FUNCTIONS
FOREIGN_ROLES = ("anon", "authenticated", "service_role", "saas_platform_admin", "saas_platform_provisioner")
REASON = "customer asked us to stop the automated replies"


def _code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


def _digest(rows) -> str:
    return hashlib.sha256(",".join(f"{i}:{s}" for i, s in rows).encode("utf-8")).hexdigest()


# =====================================================================================
# Static checks on the migration file
# =====================================================================================
class Migration0051FileTests(unittest.TestCase):
    def test_additive_only(self):
        code = re.sub(r"\$\$.*?\$\$", "", _code(MIGRATION), flags=re.S).lower()  # top-level statements only
        self.assertNotRegex(code, r"drop\s+(table|column|function|schema)")
        self.assertNotRegex(code, r"(?m)^\s*(truncate|delete\s+from|update\s+public\.messages\s+set)\s")
        self.assertNotIn("alter column", code)

    def test_every_function_is_invoker_with_pinned_search_path(self):
        code = _code(MIGRATION)
        bodies = re.findall(r"create or replace function (app\.\w+)\((.*?)\$\$;", code, flags=re.S)
        self.assertEqual(len(bodies), 9)
        for name, body in bodies:
            self.assertIn("security invoker", body, name)
            self.assertIn("set search_path = pg_catalog, pg_temp", body, name)
            self.assertNotIn("security definer", body, name)

    def test_refusals_use_the_agreed_sqlstates(self):
        codes = set(re.findall(r"errcode = '(\w+)'", _code(MIGRATION)))
        self.assertEqual(codes - {"55000", "42501", "22023", "40001", "23505", "23514"}, set())

    def test_epa_revoke_covers_every_trigger_function(self):
        code = _code(MIGRATION)
        for fn in ("app.enforce_suppression_preview_insert()", "app.enforce_suppression_batch_insert()",
                   "app.reject_suppression_audit_change()", "app.enforce_message_suppression()",
                   "app.verify_suppression_batch_at_commit()"):
            self.assertIn(f"revoke execute on function {fn} from public;", code, fn)

    def test_fk_added_not_valid_then_validated(self):
        code = _code(MIGRATION)
        self.assertRegex(code, r"references public\.dispatch_suppression_batches \(id, tenant_id\) not valid;")
        self.assertIn("validate constraint messages_suppression_batch_fkey", code)


# =====================================================================================
# Fixture
# =====================================================================================
class _B(_DbTest):
    def reply(self, conv=None, policy="ai_active_only"):
        return self.db.message(conv or self.conv, policy=policy)[0]

    def owner(self, user=OWNER, tenant=TENANT_ONE_ID):
        self.db.as_backend(tenant, user)

    def preview(self, convs=None, before=None, user=OWNER, tenant=TENANT_ONE_ID):
        self.owner(user, tenant)
        self.db.run("select * from app.bulk_suppression_preview(%s::uuid[], %s::timestamptz)",
                    ([str(c) for c in (convs if convs is not None else [self.conv])], before))
        cols = [d.name for d in self.db.cur.description]
        out = dict(zip(cols, self.db.cur.fetchone()))
        self.db.reset()
        return out

    def execute(self, preview_id, confirmation, req=None, reason=REASON, user=OWNER, tenant=TENANT_ONE_ID):
        self.owner(user, tenant)
        batch = self.db.one("select app.bulk_suppress_pending(%s, %s, %s, %s)",
                            (preview_id, confirmation, req or uuid.uuid4().hex, reason))[0]
        self.db.reset()
        return str(batch)

    def state(self, mid):
        row = self.db.one("select dispatch_state, suppression_reason, suppression_batch_id from public.messages"
                          " where id = %s", (mid,))
        return row[0], row[1], (str(row[2]) if row[2] else None)

    def batches(self):
        return self.db.one("select count(*) from public.dispatch_suppression_batches")[0]

    def as_owner_update(self, sql, params):
        def go():
            self.owner()
            self.db.run(sql, params)
        return self.db.fails(go)

    def make_state(self, state, conv=None):
        conv = conv or self.db.conversation()
        mid = self.reply(conv)
        if state == "failed":
            self.db.run("update public.messages set dispatch_state = 'failed' where id = %s", (mid,))
            return mid
        _claim(self.db, "messages", mid, "dispatched")
        if state == "sent":
            self.db.run("update public.messages set dispatch_state = 'sent', provider_message_id = %s,"
                        " claim_token = null, claim_expires_at = null where id = %s", ("wamid." + uuid.uuid4().hex, mid))
        elif state == "uncertain":
            self.db.run("update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
                        " claim_token = null, claim_expires_at = null where id = %s", (mid,))
        return mid


# =====================================================================================
# Actor, tenant and membership (B01-B07, C-5)
# =====================================================================================
class ActorTests(_B):
    def test_b01a_staff_preview_is_refused(self):
        self.reply()
        self.assertFails(self.db.fails(lambda: self.preview(user=STAFF)), "42501", "only an active owner")
        self.assertEqual(self.db.one("select count(*) from public.dispatch_suppression_previews")[0], 0)

    def test_b01b_staff_execute_is_refused(self):
        mid = self.reply()
        p = self.preview()
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", user=STAFF)), "42501")
        self.assertEqual(self.state(mid), ("pending", None, None))
        self.assertEqual(self.batches(), 0)

    def test_b02_no_verified_claims_is_refused(self):
        self.reply()
        p = self.preview()
        self.assertFails(self.db.fails(lambda: self.preview(user=None)), "42501")
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", user=None)), "42501")

    def test_b03_exposed_and_platform_roles_cannot_call_the_api(self):
        self.reply()
        for role in FOREIGN_ROLES:
            if self.db.one("select 1 from pg_roles where rolname = %s", (role,)) is None:
                continue
            for sql in ("select * from app.bulk_suppression_preview(array[%s]::uuid[], null)",
                        "select app.bulk_suppress_pending(%s, 'SUPPRESS 1', 'r', 'reason')"):
                with self.subTest(role=role, sql=sql[:40]):
                    def call():
                        self.db.run(f"set local role {role}")
                        self.db.run("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
                        self.db.run("select set_config('request.jwt.claims', %s, true)", ('{"sub": "%s"}' % OWNER,))
                        self.db.run(sql, (self.conv if "preview" in sql else str(uuid.uuid4()),))
                    self.assertFails(self.db.fails(call), "42501")

    def test_b04_wrong_tenant_context_and_foreign_conversations(self):
        mid = self.reply()
        # Owner of tenant one with the context of tenant two: no active membership there.
        self.assertFails(self.db.fails(lambda: self.preview(tenant=TENANT_TWO_ID)), "42501")
        # Context tenant one, conversation of tenant two: invisible, so no candidates and no token.
        other = self.db.conversation(TENANT_TWO_ID)
        self.db.message(other, tenant_id=TENANT_TWO_ID)
        p = self.preview(convs=[other])
        self.assertEqual((p["preview_id"], p["candidate_count"]), (None, 0))
        self.assertEqual(self.db.one("select count(*) from public.dispatch_suppression_previews")[0], 0)
        self.assertEqual(self.state(mid), ("pending", None, None))

    def test_b05_forged_preview_and_batch_rows_are_refused(self):
        p = None
        self.reply()
        p = self.preview()
        cases = {
            "preview for another tenant": (
                "insert into public.dispatch_suppression_previews (tenant_id, actor_user_id, scope, preview_digest,"
                " expected_count, expires_at) values (%s, %s, '{}', %s, 1, now() + interval '1 hour')",
                (TENANT_TWO_ID, OWNER, "0" * 64)),
            "preview for another actor": (
                "insert into public.dispatch_suppression_previews (tenant_id, actor_user_id, scope, preview_digest,"
                " expected_count, expires_at) values (%s, %s, '{}', %s, 1, now() + interval '1 hour')",
                (TENANT_ONE_ID, STAFF, "0" * 64)),
            "batch for another tenant": (
                "insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope,"
                " preview_id, preview_digest, expected_count, client_request_id)"
                " values (%s, %s, 'owner', 'reason', '{}', %s, %s, 1, 'x')",
                (TENANT_TWO_ID, OWNER, p["preview_id"], p["preview_digest"])),
            "batch for another actor": (
                "insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope,"
                " preview_id, preview_digest, expected_count, client_request_id)"
                " values (%s, %s, 'owner', 'reason', '{}', %s, %s, 1, 'x')",
                (TENANT_ONE_ID, STAFF, p["preview_id"], p["preview_digest"])),
            "batch not matching its preview": (
                "insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope,"
                " preview_id, preview_digest, expected_count, client_request_id)"
                " values (%s, %s, 'owner', 'reason', '{}', %s, %s, 1, 'x')",
                (TENANT_ONE_ID, OWNER, p["preview_id"], p["preview_digest"])),
        }
        for label, (sql, params) in cases.items():
            with self.subTest(case=label):
                expected = "23514" if label == "batch not matching its preview" else "42501"
                self.assertFails(self.as_owner_update(sql, params), expected)
        self.assertEqual(self.batches(), 0)

    def test_b06_inactive_owner_membership_is_refused(self):
        self.reply()
        for status in ("invited", "disabled"):
            with self.subTest(status=status):
                user = self.db.member(TENANT_ONE_ID, "owner", status)
                self.assertFails(self.db.fails(lambda: self.preview(user=user)), "42501")

    def test_b07_owner_disabled_between_preview_and_execute(self):
        mid = self.reply()
        user = self.db.member(TENANT_ONE_ID, "owner")
        p = self.preview(user=user)
        self.db.run("update public.tenant_users set status = 'disabled' where user_id = %s", (user,))
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", user=user)), "42501")
        self.assertEqual(self.state(mid), ("pending", None, None))

    def test_preview_of_another_owner_cannot_be_executed(self):
        self.reply()
        other = self.db.member(TENANT_ONE_ID, "owner")
        p = self.preview()
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", user=other)),
                         "42501", "another owner")

    def test_c5_replay_by_another_owner_is_refused(self):
        self.reply()
        other = self.db.member(TENANT_ONE_ID, "owner")
        p = self.preview()
        self.execute(p["preview_id"], "SUPPRESS 1", req="req-1")
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", req="req-1", user=other)),
                         "42501", "another owner")


# =====================================================================================
# Preview (B08, B22, OD-Q2-4 token)
# =====================================================================================
class PreviewTests(_B):
    def test_b08_preview_changes_no_message_and_records_one_token(self):
        mids = [self.reply() for _ in range(3)]
        snap = "select to_jsonb(m) from public.messages m where conversation_id = %s order by dispatch_seq"
        self.db.run(snap, (self.conv,))
        before = self.db.cur.fetchall()
        p = self.preview()
        self.db.run(snap, (self.conv,))
        self.assertEqual(self.db.cur.fetchall(), before)
        self.assertEqual(self.batches(), 0)
        token = self.db.one("select tenant_id, actor_user_id, preview_digest, expected_count,"
                            " expires_at - created_at, scope -> 'conversation_ids'"
                            " from public.dispatch_suppression_previews where id = %s", (p["preview_id"],))
        self.assertEqual((str(token[0]), str(token[1]), token[2], token[3]), (TENANT_ONE_ID, OWNER,
                                                                               p["preview_digest"], 3))
        self.assertEqual(token[4].total_seconds(), 600)
        self.assertEqual(token[5], [self.conv])
        seqs = [self.db.one("select dispatch_seq from public.messages where id = %s", (m,))[0] for m in mids]
        self.assertEqual(p["preview_digest"], _digest(zip(mids, seqs)))
        self.assertEqual([c["id"] for c in p["candidates"]], mids)

    def test_b08_preview_takes_no_row_lock(self):
        body = self.db.one("select pg_get_functiondef(%s::regprocedure)", (API_FUNCTIONS[0],))[0].lower()
        self.assertNotIn("for update", body)
        self.assertNotIn("for share", body)

    def test_zero_candidates_record_no_token(self):
        p = self.preview()
        self.assertEqual((p["preview_id"], p["candidate_count"], p["candidates"]), (None, 0, []))
        self.assertEqual(self.db.one("select count(*) from public.dispatch_suppression_previews")[0], 0)

    def test_empty_selection_is_refused(self):
        self.assertFails(self.db.fails(lambda: self.preview(convs=[])), "22023")

    def test_cutoff_in_the_past_excludes_later_replies(self):
        self.reply()
        p = self.preview(before="2000-01-01T00:00:00Z")
        self.assertEqual(p["candidate_count"], 0)

    def test_b22_more_than_1000_candidates_are_refused(self):
        for _ in range(1001):
            self.reply()
        self.assertFails(self.db.fails(lambda: self.preview()), "22023", "batch limit of 1000")

    def test_b22_count_bounds_are_checked_in_the_tables(self):
        def bad_count(n):
            return ("insert into public.dispatch_suppression_previews (tenant_id, actor_user_id, scope,"
                    " preview_digest, expected_count, expires_at) values (%s, %s, '{}', %s, %s, now())",
                    (TENANT_ONE_ID, OWNER, "0" * 64, n))
        for n in (0, 1001):
            with self.subTest(count=n):
                self.assertFails(self.as_owner_update(*bad_count(n)), "23514")


# =====================================================================================
# Execute (B09-B12, B23, B25, B26)
# =====================================================================================
class ExecuteTests(_B):
    def test_b11_confirmed_suppression_of_three_replies(self):
        mids = [self.reply() for _ in range(3)]
        p = self.preview()
        batch = self.execute(p["preview_id"], "SUPPRESS 3", req="req-b11")
        for mid in mids:
            self.assertEqual(self.state(mid), ("suppressed", "owner_bulk", batch))
        row = self.db.one(
            "select tenant_id, actor_user_id, actor_role, reason, preview_id, preview_digest, expected_count,"
            " client_request_id, xact_id = pg_current_xact_id(), scope = (select scope from"
            " public.dispatch_suppression_previews where id = b.preview_id)"
            " from public.dispatch_suppression_batches b where id = %s", (batch,))
        self.assertEqual([str(row[0]), str(row[1]), row[2], row[3], str(row[4]), row[5], row[6], row[7], row[8],
                          row[9]],
                         [TENANT_ONE_ID, OWNER, "owner", REASON, str(p["preview_id"]), p["preview_digest"], 3,
                          "req-b11", True, True])

    def test_b09_confirmation_text_must_match_exactly(self):
        mids = [self.reply() for _ in range(3)]
        p = self.preview()
        for text in ("SUPPRESS 2", "suppress 3", "SUPPRESS  3", " SUPPRESS 3", "SUPPRESS 3 ", "", None):
            with self.subTest(text=text):
                self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], text)), "22023")
        self.assertEqual({self.state(m) for m in mids}, {("pending", None, None)})
        self.assertEqual(self.batches(), 0)

    def test_reason_and_request_id_are_required(self):
        self.reply()
        p = self.preview()
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", reason="  ab ")), "22023")
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", req="x" * 201)), "22023")

    def test_b10_unknown_preview_is_refused(self):
        self.reply()
        self.assertFails(self.db.fails(lambda: self.execute(str(uuid.uuid4()), "SUPPRESS 1")), "42501")

    def test_b10_a_preview_token_cannot_be_altered(self):
        self.reply()
        p = self.preview()
        for sql in ("update public.dispatch_suppression_previews set expected_count = 2 where id = %s",
                    "delete from public.dispatch_suppression_previews where id = %s"):
            with self.subTest(sql=sql[:30]):
                self.assertFails(self.db.fails(sql, (p["preview_id"],)), "42501", "append-only")

    def test_expired_preview_is_refused(self):
        mid = self.reply()
        p = self.preview()
        self.db.run("set local session_replication_role = replica")
        self.db.run("update public.dispatch_suppression_previews set created_at = clock_timestamp() - interval"
                    " '20 minutes', expires_at = clock_timestamp() - interval '10 minutes' where id = %s",
                    (p["preview_id"],))
        self.db.run("set local session_replication_role = origin")
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1")), "40001", "expired")
        self.assertEqual(self.state(mid), ("pending", None, None))

    def test_b12_reply_claimed_after_the_preview_makes_execute_stale(self):
        m1, m2 = self.reply(), self.reply()
        p = self.preview()
        _claim(self.db, "messages", m1, "dispatched")
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 2")), "40001", "changed")
        self.assertEqual(self.state(m1)[0], "dispatched")
        self.assertEqual(self.state(m2), ("pending", None, None))
        self.assertEqual(self.batches(), 0)

    def test_b26_reply_allocated_after_the_preview_makes_execute_stale(self):
        m1 = self.reply()
        p = self.preview()
        m2 = self.reply()   # created_at = this transaction's start, before the frozen cut-off
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1")), "40001")
        self.assertEqual({self.state(m1), self.state(m2)}, {("pending", None, None)})

    def test_b25_idempotent_replay_and_request_id_reuse(self):
        mid = self.reply()
        p = self.preview()
        batch = self.execute(p["preview_id"], "SUPPRESS 1", req="req-25")
        self.assertEqual(self.execute(p["preview_id"], "SUPPRESS 1", req="req-25"), batch)
        self.assertEqual(self.batches(), 1)
        self.assertEqual(self.state(mid), ("suppressed", "owner_bulk", batch))
        self.reply()
        p2 = self.preview()
        self.assertFails(self.db.fails(lambda: self.execute(p2["preview_id"], "SUPPRESS 1", req="req-25")), "23505")

    def test_a_preview_executes_at_most_once(self):
        self.reply()
        p = self.preview()
        self.execute(p["preview_id"], "SUPPRESS 1", req="a")
        self.assertFails(self.db.fails(lambda: self.execute(p["preview_id"], "SUPPRESS 1", req="b")), "23505")

    def test_b23_failure_at_any_point_leaves_no_partial_state(self):
        mids = [self.reply() for _ in range(2)]
        p = self.preview()
        self.db.run("set constraints all immediate")
        self.db.run("create function public.inj51() returns trigger language plpgsql as"
                    " $f$ begin raise exception 'INJECTED 0051'; end $f$")
        points = {
            "after_batch_insert": ("create trigger inj51 after insert on public.dispatch_suppression_batches"
                                   " for each row execute function public.inj51()", False),
            "after_message_update": ("create trigger inj51 after update on public.messages for each row"
                                     " when (new.suppression_reason = 'owner_bulk') execute function public.inj51()",
                                     False),
            "at_commit": ("create constraint trigger inj51 after insert on public.dispatch_suppression_batches"
                          " deferrable initially deferred for each row execute function public.inj51()", True),
        }
        for label, (ddl, at_commit) in points.items():
            with self.subTest(point=label):
                def go():
                    self.db.run(ddl)
                    self.execute(p["preview_id"], "SUPPRESS 2")
                self.assertFails(self.db.fails(go, immediate=at_commit), None, "INJECTED 0051")
                self.assertEqual({self.state(m) for m in mids}, {("pending", None, None)})
                self.assertEqual(self.batches(), 0)


# =====================================================================================
# messages_suppression_guard (B13, B15-B21, X51-H4)
# =====================================================================================
class GuardTests(_B):
    def test_b17_pending_to_suppressed_without_a_reason_is_refused(self):
        mid = self.reply()
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (self.conv,))
        sql = "update public.messages set dispatch_state = 'suppressed' where id = %s"
        self.assertFails(self.db.fails(sql, (mid,)), "23514", "needs a reason")
        self.assertFails(self.as_owner_update(sql, (mid,)), "23514", "needs a reason")

    def test_b15_j3_mode_suppression_is_labelled_and_releases_the_head(self):
        m1 = self.reply()
        m2 = self.reply(policy="any_mode")
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (self.conv,))
        self.db.as_backend(TENANT_ONE_ID)
        claim = dispatch_engine.claim_head(self.db.cur, tenant_id=TENANT_ONE_ID, conversation_id=self.conv,
                                           lease_s=30)
        self.db.reset()
        self.assertEqual(str(claim.source_id), m2)
        self.assertEqual(self.state(m1), ("suppressed", "mode_ineligible", None))

    def test_b15_negative_control_the_unlabelled_j3_update_is_refused(self):
        """Documents F51-02: the pre-0051 J3 statement would leave the head stuck."""
        m1 = self.reply()
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (self.conv,))
        def old_j3():
            self.db.as_backend(TENANT_ONE_ID)
            self.db.run("update public.messages set dispatch_state = 'suppressed' where id = %s"
                        " and dispatch_state = 'pending'", (m1,))
        self.assertFails(self.db.fails(old_j3), "23514", "needs a reason")
        self.assertEqual(self.state(m1), ("pending", None, None))

    def test_b16_forged_mode_ineligible_is_refused(self):
        active = self.reply()                                   # ai_active conversation
        human_conv = self.db.conversation()
        any_mode = self.reply(human_conv, policy="any_mode")    # any_mode intent
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (human_conv,))
        sql = ("update public.messages set dispatch_state = 'suppressed', suppression_reason = 'mode_ineligible'"
               " where id = %s")
        for mid in (active, any_mode):
            with self.subTest(mid=mid):
                self.assertFails(self.as_owner_update(sql, (mid,)), "23514", "mode_ineligible needs")

    def test_b18_batch_of_another_transaction_is_refused(self):
        mid = self.reply()
        p = self.preview()
        self.db.run("set local session_replication_role = replica")
        old = str(self.db.one(
            "insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope,"
            " preview_id, preview_digest, expected_count, client_request_id, xact_id)"
            " values (%s, %s, 'owner', 'old batch', '{}', %s, %s, 1, 'old', '1'::xid8) returning id",
            (TENANT_ONE_ID, OWNER, p["preview_id"], p["preview_digest"]))[0])
        self.db.run("set local session_replication_role = origin")
        self.assertFails(self.as_owner_update(
            "update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
            " suppression_batch_id = %s where id = %s", (old, mid)), "23514", "written in this transaction")

    def test_b19_provenance_is_written_once_and_only_with_the_transition(self):
        done = self.reply()
        p = self.preview()
        batch = self.execute(p["preview_id"], "SUPPRESS 1")
        pending = self.reply()
        cases = {
            "changed later": ("update public.messages set suppression_reason = 'mode_ineligible',"
                              " suppression_batch_id = null where id = %s", (done,)),
            "cleared later": ("update public.messages set suppression_reason = null, suppression_batch_id = null"
                              " where id = %s", (done,)),
            "set without the transition": ("update public.messages set suppression_reason = 'owner_bulk',"
                                           " suppression_batch_id = %s where id = %s", (batch, pending)),
        }
        for label, (sql, params) in cases.items():
            with self.subTest(case=label):
                self.assertFails(self.db.fails(sql, params), "23514")
                self.assertFails(self.as_owner_update(sql, params), "23514")
        self.assertFails(self.db.fails(
            "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, body_text,"
            " suppression_reason) values (%s, %s, %s, 'outbound', 'assistant', 'x', 'mode_ineligible')",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], self.conv)), "23514")

    def test_b13_non_pending_rows_are_never_candidates_nor_bulk_suppressible(self):
        others = {state: self.make_state(state) for state in ("dispatched", "uncertain", "sent", "failed")}
        legit = self.reply()
        convs = [self.conv] + [self.db.one("select conversation_id from public.messages where id = %s", (m,))[0]
                               for m in others.values()]
        p = self.preview(convs=convs)
        self.assertEqual([c["id"] for c in p["candidates"]], [legit])
        batch = self.execute(p["preview_id"], "SUPPRESS 1")
        for state, mid in others.items():
            with self.subTest(state=state):
                self.assertFails(self.as_owner_update(
                    "update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
                    " suppression_batch_id = %s where id = %s", (batch, mid)), "23514")
                self.assertEqual(self.state(mid)[0], state)

    def test_b20_staff_intents_and_inbound_rows_are_never_candidates(self):
        seq = self.db.next_seq(self.conv)
        staff = str(self.db.one(
            "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, body_text,"
            " dispatch_seq, dispatch_state, send_policy) values (%s, %s, %s, 'outbound', 'staff', 'from staff', %s,"
            " 'pending', 'any_mode') returning id", (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], self.conv, seq))[0])
        self.db.register("message", TENANT_ONE_ID, self.conv, seq, staff)
        self.db.legacy_message(self.conv, direction="inbound")
        legit = self.reply()
        p = self.preview()
        self.assertEqual([c["id"] for c in p["candidates"]], [legit])
        batch = self.execute(p["preview_id"], "SUPPRESS 1")
        self.assertFails(self.as_owner_update(
            "update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
            " suppression_batch_id = %s where id = %s", (batch, staff)), "23514", "only to pending AI replies")

    def test_b21_any_mode_intents_such_as_the_fallback_acknowledgement_are_excluded(self):
        ack = self.reply(policy="any_mode")
        legit = self.reply()
        p = self.preview()
        self.assertEqual([c["id"] for c in p["candidates"]], [legit])
        batch = self.execute(p["preview_id"], "SUPPRESS 1")
        self.assertFails(self.as_owner_update(
            "update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
            " suppression_batch_id = %s where id = %s", (batch, ack)), "23514", "only to pending AI replies")
        self.assertEqual(self.state(ack), ("pending", None, None))

    def test_x51_h4_quotation_delivery_is_never_a_candidate(self):
        did, _ = self.db.delivery(self.conv)
        m = self.reply()
        p = self.preview()
        self.assertEqual([c["id"] for c in p["candidates"]], [m])
        self.execute(p["preview_id"], "SUPPRESS 1")
        self.assertEqual(self.db.one("select dispatch_state from public.quotation_deliveries where id = %s",
                                     (did,))[0], "pending")


# =====================================================================================
# 0050 interaction (X51-H1..H3)
# =====================================================================================
class HeadInteractionTests(_B):
    def claim(self, conv=None):
        self.db.as_backend(TENANT_ONE_ID)
        claim = dispatch_engine.claim_head(self.db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv or self.conv,
                                           lease_s=30)
        self.db.reset()
        return claim

    def test_x51_h1_suppressing_the_head_releases_the_next_intent(self):
        head = self.reply()
        nxt = self.reply(policy="any_mode")
        p = self.preview()
        self.execute(p["preview_id"], "SUPPRESS 1")
        self.assertEqual(self.state(head)[0], "suppressed")
        self.assertEqual(str(self.claim().source_id), nxt)

    def test_x51_h2_an_uncertain_head_still_blocks_after_bulk_suppression(self):
        head = self.make_state("uncertain", self.conv)
        later = [self.reply() for _ in range(2)]
        p = self.preview()
        self.assertEqual([c["id"] for c in p["candidates"]], later)
        self.execute(p["preview_id"], "SUPPRESS 2")
        new = self.reply(policy="any_mode")
        self.assertIsNone(self.claim())
        self.assertFails(self.db.fails(lambda: _claim(self.db, "messages", new, "dispatched")), "23514",
                         "dispatch_head:")
        self.assertEqual(self.state(head)[0], "uncertain")

    def test_x51_h3_suppressing_behind_an_in_flight_head(self):
        head = self.make_state("dispatched", self.conv)
        behind = self.reply()
        p = self.preview()
        self.execute(p["preview_id"], "SUPPRESS 1")
        self.assertEqual(self.state(behind)[0], "suppressed")
        self.db.run("update public.messages set dispatch_state = 'sent', provider_message_id = 'wamid.h3',"
                    " claim_token = null, claim_expires_at = null where id = %s", (head,))
        self.assertEqual(self.state(head)[0], "sent")


# =====================================================================================
# Structure, ACL matrix and search_path (B24, B27, B30, B31)
# =====================================================================================
class StructureTests(_B):
    def test_b30_api_acl_matrix(self):
        for fn in API_FUNCTIONS + HELPERS:
            grantees = {r[0] for r in self.db.cur.execute(
                "select coalesce(r.rolname, 'PUBLIC') from pg_proc p"
                " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
                " left join pg_roles r on r.oid = x.grantee"
                " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner",
                (fn,)).fetchall()}
            self.assertEqual(grantees, {"app_backend"}, fn)
            for role in FOREIGN_ROLES:
                if self.db.one("select 1 from pg_roles where rolname = %s", (role,)):
                    self.assertFalse(self.db.one("select has_function_privilege(%s, %s, 'EXECUTE')",
                                                 (role, fn))[0], (role, fn))

    def test_b27_trigger_functions_are_executable_by_the_owner_only(self):
        for fn in TRIGGER_FUNCTIONS:
            grantees = self.db.cur.execute(
                "select coalesce(r.rolname, 'PUBLIC') from pg_proc p"
                " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
                " left join pg_roles r on r.oid = x.grantee"
                " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner",
                (fn,)).fetchall()
            self.assertEqual(grantees, [], fn)

    def test_b31_search_path_pinned_and_relations_qualified(self):
        for fn in ALL_FUNCTIONS:
            secdef, config, body = self.db.one("select prosecdef, proconfig, pg_get_functiondef(oid) from pg_proc"
                                               " where oid = %s::regprocedure", (fn,))
            self.assertFalse(secdef, fn)
            self.assertEqual(config, ["search_path=pg_catalog, pg_temp"], fn)
            code = re.sub(r"--[^\n]*", "", body)
            code = re.sub(r"'(?:[^']|'')*'", "''", code)   # string literals
            self.assertIsNone(re.search(r"(?<![\w.])(messages|conversations|tenant_users|"
                                        r"dispatch_suppression_batches|dispatch_suppression_previews)\b", code), fn)

    def test_b31_decoy_relations_change_nothing(self):
        mids = [self.reply() for _ in range(2)]
        self.db.run("create schema evil51")
        self.db.run("create table evil51.messages (like public.messages)")
        self.db.run("create temp table messages (like public.messages)")
        self.db.run("grant usage on schema evil51 to app_backend")
        self.db.run("grant select on evil51.messages to app_backend")
        self.db.run("set local search_path = evil51, public")
        p = self.preview()
        self.assertEqual([c["id"] for c in p["candidates"]], mids)
        self.execute(p["preview_id"], "SUPPRESS 2")
        self.assertEqual({self.state(m)[0] for m in mids}, {"suppressed"})

    def test_rls_forced_and_tenant_keyed(self):
        for table in ("dispatch_suppression_previews", "dispatch_suppression_batches"):
            self.assertEqual(self.db.one("select relrowsecurity, relforcerowsecurity from pg_class"
                                         " where oid = %s::regclass", ("public." + table,)), (True, True))
            privs = {p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                     if self.db.one("select has_table_privilege('app_backend', %s, %s)", ("public." + table, p))[0]}
            self.assertEqual(privs, {"SELECT", "INSERT"}, table)

    def test_tenant_two_cannot_see_tenant_one_audit(self):
        self.reply()
        p = self.preview()
        self.execute(p["preview_id"], "SUPPRESS 1")
        self.db.as_backend(TENANT_TWO_ID)
        self.assertEqual(self.db.one("select (select count(*) from public.dispatch_suppression_batches),"
                                     " (select count(*) from public.dispatch_suppression_previews)"), (0, 0))
        self.db.reset()

    def test_b24_audit_rows_are_append_only_for_every_role(self):
        self.reply()
        p = self.preview()
        batch = self.execute(p["preview_id"], "SUPPRESS 1")
        statements = ("update public.dispatch_suppression_batches set reason = 'rewritten' where id = %s",
                      "delete from public.dispatch_suppression_batches where id = %s")
        for sql in statements:
            with self.subTest(actor="migration owner", sql=sql[:6]):
                self.assertFails(self.db.fails(sql, (batch,)), "42501", "append-only")
            with self.subTest(actor="app_backend", sql=sql[:6]):
                self.assertFails(self.as_owner_update(sql, (batch,)), "42501")
            if self.db.one("select 1 from pg_roles where rolname = 'saas_platform_provisioner'"):
                with self.subTest(actor="provisioner", sql=sql[:6]):
                    def as_provisioner():
                        self.db.run("set local role saas_platform_provisioner")
                        self.db.run(sql, (batch,))
                    self.assertFails(self.db.fails(as_provisioner), "42501")
        # Flush pending checks (TRUNCATE refuses them first: 55006). In the owner's context: on PG18 a
        # deferred trigger runs as the role that queued it (app_backend), under its RLS.
        self.owner()
        self.db.run("set constraints all immediate")
        self.db.reset()
        for table in ("dispatch_suppression_batches", "dispatch_suppression_previews"):
            with self.subTest(truncate=table):
                error = self.db.fails(f"truncate public.{table}")
                self.assertIsNotNone(error)
                self.assertIn(error.sqlstate, ("42501", "0A000"))
            self.assertTrue(self.db.one("select exists (select 1 from pg_trigger where tgrelid = %s::regclass"
                                        " and tgname = %s)", ("public." + table, table + "_no_truncate"))[0])
        self.assertEqual(self.batches(), 1)

    def test_b24_audit_clock_and_transaction_are_forced(self):
        self.reply()
        p = self.preview()
        scope, digest = self.db.one("select scope::text, preview_digest from public.dispatch_suppression_previews"
                                    " where id = %s", (p["preview_id"],))
        self.owner()
        row = self.db.one(
            "insert into public.dispatch_suppression_previews (tenant_id, actor_user_id, scope, preview_digest,"
            " expected_count, created_at, expires_at) values (%s, %s, %s::jsonb, %s, 1, '2000-01-01', '2100-01-01')"
            " returning id, created_at > now() - interval '1 minute', expires_at - created_at",
            (TENANT_ONE_ID, OWNER, scope, digest))
        pid, recent, validity = row
        self.assertTrue(recent)
        self.assertEqual(validity.total_seconds(), 600)
        batch = self.db.one(
            "insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope,"
            " preview_id, preview_digest, expected_count, client_request_id, xact_id, created_at)"
            " values (%s, %s, 'owner', 'reason', %s::jsonb, %s, %s, 1, 'direct', '1'::xid8, '2000-01-01')"
            " returning xact_id = pg_current_xact_id(), created_at > now() - interval '1 minute'",
            (TENANT_ONE_ID, OWNER, scope, pid, digest))
        self.db.reset()
        self.assertEqual(batch, (True, True))


# =====================================================================================
# Review round 1 (R1-1): the exact set is enforced by the database, not only by the API
# =====================================================================================
class ExactSetTests(_B):
    def test_r1_api_batch_passes_the_commit_check(self):
        self.reply()
        p = self.preview()
        def go():
            self.execute(p["preview_id"], "SUPPRESS 1")
            self.owner()          # the check runs at the flush, in the committing context
        self.assertSucceeds(self.db.fails(go, immediate=True))

    def test_r1_check_fails_closed_when_the_rows_are_hidden(self):
        """The commit check counts rows under RLS: with another tenant's context they are missing."""
        self.reply()
        self.db.run("set constraints all immediate")   # settle the reply's own 0050 commit check first
        self.db.run("set constraints all deferred")
        p = self.preview()

        def go():
            self.execute(p["preview_id"], "SUPPRESS 1")
            self.db.as_backend(TENANT_TWO_ID)   # app_backend, tenant two: the batch's rows are invisible
        self.assertFails(self.db.fails(go, immediate=True), "23514", "covers 0 message(s)")

    def test_r1_extra_message_under_a_batch_is_refused_at_commit(self):
        self.reply()
        other_conv = self.db.conversation()
        extra = self.reply(other_conv)          # eligible, but outside the previewed scope
        p = self.preview()

        def go():
            batch = self.execute(p["preview_id"], "SUPPRESS 1")
            self.owner()
            self.db.run("update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
                        " suppression_batch_id = %s where id = %s", (batch, extra))
            self.db.reset()
        # Refused at the update already (scope check), before the commit-time exact-set check.
        self.assertFails(self.db.fails(go, immediate=True), "23514", "outside the scope of its batch")
        self.assertEqual(self.state(extra), ("pending", None, None))

    def test_r1_early_check_then_extra_row_is_refused(self):
        """Firing the commit check early (SET CONSTRAINTS ALL IMMEDIATE) does not reopen the batch."""
        self.reply()
        p = self.preview()
        batch = self.execute(p["preview_id"], "SUPPRESS 1")
        self.owner()
        self.db.run("set constraints all immediate")   # the exact-set check fires now, and passes
        self.db.run("set constraints all deferred")    # back to normal for the new replies (0050 H2.4)
        self.db.reset()
        same_scope = self.reply()                       # created_at = transaction start: inside the cut-off
        outside = self.reply(self.db.conversation())
        for target, contains in ((same_scope, "already covers its 1 previewed"), (outside, "outside the scope")):
            with self.subTest(contains=contains):
                self.assertFails(self.as_owner_update(
                    "update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
                    " suppression_batch_id = %s where id = %s", (batch, target)), "23514", contains)

    def test_r1_batch_cannot_cover_more_rows_than_its_count(self):
        m1, m2 = self.reply(), self.reply()
        p = self.preview()
        self.db.run("set local session_replication_role = replica")   # a 1-row batch for a 2-row scope
        batch = str(self.db.one(
            "insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope,"
            " preview_id, preview_digest, expected_count, client_request_id) select tenant_id, actor_user_id,"
            " 'owner', 'cap test', scope, id, preview_digest, 1, 'cap' from public.dispatch_suppression_previews"
            " where id = %s returning id", (p["preview_id"],))[0])
        self.db.run("set local session_replication_role = origin")
        sql = ("update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
               " suppression_batch_id = %s where id = any(%s::uuid[])")

        def both():
            self.owner()
            self.db.run(sql, (batch, [m1, m2]))
        self.assertFails(self.db.fails(both), "23514", "already covers its 1 previewed")

    def test_r1_batch_with_fewer_rows_than_previewed_is_refused_at_commit(self):
        m1, m2 = self.reply(), self.reply()
        p = self.preview()

        def go():
            self.owner()
            batch = self.db.one(
                "insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope,"
                " preview_id, preview_digest, expected_count, client_request_id) select tenant_id, actor_user_id,"
                " 'owner', 'direct path', scope, id, preview_digest, expected_count, 'direct-r1'"
                " from public.dispatch_suppression_previews where id = %s returning id", (p["preview_id"],))[0]
            self.db.run("update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',"
                        " suppression_batch_id = %s where id = %s", (batch, m1))
            # stays in the owner's context: the check must see the one row and refuse 1 of 2
        self.assertFails(self.db.fails(go, immediate=True), "23514", "covers 1 message(s), not exactly its previewed set of 2")
        self.assertEqual({self.state(m1), self.state(m2)}, {("pending", None, None)})

    def test_r1_hand_made_preview_must_match_the_real_candidates(self):
        self.reply()
        p = self.preview()
        scope = self.db.one("select scope::text from public.dispatch_suppression_previews where id = %s",
                            (p["preview_id"],))[0]
        insert = ("insert into public.dispatch_suppression_previews (tenant_id, actor_user_id, scope, preview_digest,"
                  " expected_count, expires_at) values (%s, %s, %s::jsonb, %s, %s, now())")
        cases = {
            "forged digest": ((TENANT_ONE_ID, OWNER, scope, "b" * 64, 1), "40001"),
            "forged count": ((TENANT_ONE_ID, OWNER, scope, p["preview_digest"], 2), "40001"),
            "malformed scope": ((TENANT_ONE_ID, OWNER, '{"conversation_ids": []}', p["preview_digest"], 1), "23514"),
            "invalid cut-off": ((TENANT_ONE_ID, OWNER,
                                 '{"conversation_ids": ["%s"], "created_before": "not a time"}' % self.conv,
                                 p["preview_digest"], 1), "23514"),
            "invalid conversation id": ((TENANT_ONE_ID, OWNER,
                                         '{"conversation_ids": ["not-a-uuid"], "created_before": "2000-01-01T00:00:00Z"}',
                                         p["preview_digest"], 1), "23514"),
            "future cut-off": ((TENANT_ONE_ID, OWNER,
                                '{"conversation_ids": ["%s"], "created_before": "2999-01-01T00:00:00Z"}' % self.conv,
                                p["preview_digest"], 1), "23514"),
        }
        for label, (params, code) in cases.items():
            with self.subTest(case=label):
                self.assertFails(self.as_owner_update(insert, params), code)


# =====================================================================================
# B14: concurrent dispatch race (committed data, several connections)
# =====================================================================================
class ConcurrencyTests(SaasDatabaseTestCase):
    def setUp(self):
        self.admin = _Db()
        self.admin.conn.autocommit = True
        self.convs: list[str] = []
        self.previews: list[str] = []

    def tearDown(self):
        for conv in self.convs:
            self.admin.run("delete from public.customers where id = (select customer_id from public.conversations"
                           " where id = %s)", (conv,))
        if self.previews:
            with self.admin.conn.transaction():
                self.admin.run("set local session_replication_role = replica")
                self.admin.run("delete from public.dispatch_suppression_batches where preview_id = any(%s::uuid[])",
                               (self.previews,))
                self.admin.run("delete from public.dispatch_suppression_previews where id = any(%s::uuid[])",
                               (self.previews,))
        self.admin.conn.close()

    def _conv_with_replies(self, n=2):
        conv = self.admin.conversation()
        self.convs.append(conv)
        with self.admin.conn.transaction():
            mids = [self.admin.message(conv)[0] for _ in range(n)]
        return conv, mids

    def _owner_db(self):
        db = _Db()
        db.as_backend(TENANT_ONE_ID, OWNER)
        return db

    def _preview(self, conv):
        db = self._owner_db()
        try:
            pid = db.one("select preview_id from app.bulk_suppression_preview(array[%s]::uuid[], null)", (conv,))[0]
            db.conn.commit()
        finally:
            db.conn.close()
        self.previews.append(str(pid))
        return str(pid)

    def _states(self, mids):
        return [self.admin.one("select dispatch_state from public.messages where id = %s", (m,))[0] for m in mids]

    def _worker_once(self, conv, sent: list):
        db = _Db()
        try:
            db.as_backend(TENANT_ONE_ID)
            claim = dispatch_engine.claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=30)
            if claim is not None:
                db.run("update public.messages set dispatch_state = 'sent', provider_message_id = %s,"
                       " claim_token = null, claim_expires_at = null where id = %s",
                       ("wamid." + uuid.uuid4().hex, str(claim.source_id)))
                sent.append(str(claim.source_id))
            db.conn.commit()
            return claim
        finally:
            db.conn.close()

    def _execute(self, pid, n):
        db = self._owner_db()
        try:
            batch = db.one("select app.bulk_suppress_pending(%s, %s, %s, 'race test')",
                           (pid, f"SUPPRESS {n}", uuid.uuid4().hex))[0]
            db.conn.commit()
            return batch
        finally:
            db.conn.close()

    def test_b14a_worker_commits_first_then_execute_is_stale(self):
        conv, mids = self._conv_with_replies()
        pid = self._preview(conv)
        sent: list = []
        self.assertIsNotNone(self._worker_once(conv, sent))
        with self.assertRaises(errors.SerializationFailure):
            self._execute(pid, 2)
        self.assertEqual(self._states(mids), ["sent", "pending"])

    def test_b14b_execute_commits_first_then_the_worker_finds_nothing(self):
        conv, mids = self._conv_with_replies()
        pid = self._preview(conv)
        self._execute(pid, 2)
        sent: list = []
        self.assertIsNone(self._worker_once(conv, sent))
        self.assertEqual(sent, [])
        self.assertEqual(self._states(mids), ["suppressed", "suppressed"])

    def test_b14c_worker_waits_on_the_bulk_locks_and_skips(self):
        conv, mids = self._conv_with_replies()
        pid = self._preview(conv)
        owner = self._owner_db()
        worker = _Db()
        try:
            owner.one("select app.bulk_suppress_pending(%s, 'SUPPRESS 2', %s, 'lock test')", (pid, uuid.uuid4().hex))
            worker.as_backend(TENANT_ONE_ID)
            worker.run("set local lock_timeout = '300ms'")
            with self.assertRaises(errors.LockNotAvailable):
                dispatch_engine.claim_head(worker.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=30)
            worker.conn.rollback()
            owner.conn.commit()
        finally:
            owner.conn.close()
            worker.conn.close()
        self.assertIsNone(self._worker_once(conv, []))
        self.assertEqual(self._states(mids), ["suppressed", "suppressed"])

    def test_b14_race_repeated_50_times_has_no_overlap_and_no_deadlock(self):
        outcomes = {"bulk_won": 0, "worker_won": 0}
        for _ in range(50):
            conv, mids = self._conv_with_replies()
            pid = self._preview(conv)
            barrier = threading.Barrier(2)
            sent: list = []
            result: dict = {}

            def bulk():
                barrier.wait()
                try:
                    result["bulk"] = self._execute(pid, 2)
                except errors.Error as e:  # noqa: PERF203
                    result["bulk_error"] = e

            def worker():
                barrier.wait()
                try:
                    result["claim"] = self._worker_once(conv, sent)
                except errors.Error as e:
                    result["worker_error"] = e

            threads = [threading.Thread(target=bulk), threading.Thread(target=worker)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertNotIn("worker_error", result, result.get("worker_error"))
            states = self._states(mids)
            if "bulk" in result:
                outcomes["bulk_won"] += 1
                self.assertEqual(states, ["suppressed", "suppressed"])
                self.assertEqual(sent, [])
            else:
                outcomes["worker_won"] += 1
                self.assertIsInstance(result["bulk_error"], errors.SerializationFailure, result["bulk_error"])
                self.assertEqual(states, ["sent", "pending"])
                self.assertEqual(sent, [mids[0]])
            self.assertFalse(set(sent) & {m for m, s in zip(mids, states) if s == "suppressed"})
        print(f"\nB14 race outcomes over 50 runs: {outcomes}")

    def test_r1_2_concurrent_replay_of_one_request_returns_the_same_batch(self):
        conv, mids = self._conv_with_replies()
        pid = self._preview(conv)
        req = uuid.uuid4().hex
        barrier = threading.Barrier(2)
        results: list = []

        def call():
            db = self._owner_db()
            try:
                barrier.wait()
                results.append(str(db.one("select app.bulk_suppress_pending(%s, 'SUPPRESS 2', %s, 'replay test')",
                                          (pid, req))[0]))
                db.conn.commit()
            except errors.Error as e:  # noqa: PERF203
                results.append(e)
            finally:
                db.conn.close()

        threads = [threading.Thread(target=call) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(isinstance(r, str) for r in results), results)
        self.assertEqual(results[0], results[1])
        self.assertEqual(self._states(mids), ["suppressed", "suppressed"])
        self.assertEqual(self.admin.one("select count(*) from public.dispatch_suppression_batches"
                                        " where client_request_id = %s", (req,))[0], 1)
