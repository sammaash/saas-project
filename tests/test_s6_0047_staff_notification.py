"""S6 migration 0047: staff notification fencing, database-enforced staff actor, EPA-O1.

Proves at the database level (PG17 and PG18, disposable clusters):

* requirements 0047_UPDATED_REQUIREMENTS.md section 5 (normal, failure, recovery, staff,
  legacy, trigger isolation, permissions and security);
* D47_ACTOR_MODEL.md section 6, tests AT-1 to AT-16 (AT-14 here at database level; the
  8406072 application suites are run separately as ``rel47``);
* MIGRATION_0047_SCOPE.md section 4: W1 (witness), W2 (claim race), A1, A2, E1-E3 (EPA-O1).

The J6 worker does not exist yet. "J6 sends once" is therefore proven as "exactly one claim
of the re-queued row can succeed"; the send itself is out of scope for 0047.

Every behaviour test runs in one transaction that is rolled back. The two concurrency tests
commit their own fixture rows and remove them with the migration-level connection.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time
import unittest
import uuid
from pathlib import Path

from psycopg import errors

try:
    from .saas_test_support import (
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )

MIGRATION = (
    Path(__file__).resolve().parents[1] / "db" / "migrations" / "0047_staff_notification_fencing.sql"
)
CONFIRM = "MAY BE DUPLICATE"
PLATFORM_FN = "app.platform_handover_staff_action"
EPA_FUNCTIONS = (
    "app.enforce_webhook_event_lease()",
    "app.reject_reconciliation_change()",
    "app.enforce_reconciliation_actor()",
    "app.enforce_message_dispatch()",
    "app.enforce_quotation_delivery_dispatch()",
    "app.enforce_intent_insert()",
    "app.enforce_delivery_intent_insert()",
    "app.reject_handover_staff_action_change()",
    "app.enforce_handover_staff_action_actor()",
    "app.enforce_handover_insert()",
    "app.enforce_handover_notification()",
)


def _code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


# =====================================================================================
# Static checks on the migration file
# =====================================================================================
class Migration0047FileTests(unittest.TestCase):
    def test_additive_only(self):
        code = _code(MIGRATION).lower()
        for forbidden in ("drop table", "drop column", "truncate public", "delete from"):
            self.assertNotIn(forbidden, code)
        # The only update statement is inside the reviewed platform function.
        self.assertEqual(len(re.findall(r"update public\.handover_requests", code)), 1)
        self.assertEqual(re.findall(r"drop constraint (\w+)", code), ["handover_requests_status_check"])
        self.assertRegex(code, r"check \(status in \('pending', 'notifying', 'notified', 'uncertain', 'in_progress',\s+'resolved', 'failed'\)\)\s+not valid;")
        self.assertIn("validate constraint handover_requests_status_check", code)

    def test_grants_are_exact(self):
        code = _code(MIGRATION)
        self.assertNotRegex(code, r"\bgrant\b[^;]*\bto\b[^;]*\b(anon|authenticated|service_role)\b")
        self.assertEqual(
            re.findall(r"grant ([^;]*?)\s+to saas_platform_admin;", code),
            [f"execute on function {PLATFORM_FN}(uuid, uuid, text, text, text)"],
        )
        provisioner = [g.replace("\n", " ") for g in re.findall(r"grant ([^;]*?)\s+to saas_platform_provisioner;", code)]
        self.assertEqual(len(provisioner), 4, provisioner)
        self.assertRegex(code, r"grant select, insert on public\.handover_staff_actions to app_backend;")
        self.assertRegex(code, r"revoke delete on public\.handover_requests from app_backend;")

    def test_delete_revoke_is_verified_fail_closed(self):
        code = _code(MIGRATION)
        self.assertIn("has_table_privilege('app_backend', 'public.handover_requests', 'DELETE')", code)

    def test_epa_section_covers_all_trigger_functions(self):
        code = _code(MIGRATION)
        block = code[code.index("revoke execute on function"):]
        block = block[: block.index("from public;")]
        for fn in EPA_FUNCTIONS:
            self.assertIn(fn, block, fn)


# =====================================================================================
# Database fixture
# =====================================================================================
class _Db:
    """One superuser connection inside one transaction; always rolled back."""

    def __init__(self):
        self.conn = _connect()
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
    def as_backend(self, tenant_id, user_id=None):
        self.run("reset role")
        self.run("set local role app_backend")
        self.run("select set_config('app.tenant_id', %s, true)", (str(tenant_id) if tenant_id else "",))
        claims = json.dumps({"sub": str(user_id)}) if user_id else ""
        self.run("select set_config('request.jwt.claims', %s, true)", (claims,))

    def as_platform(self, user_id, register=True):
        self.reset()
        if register:
            self.run(
                "insert into public.platform_admins (user_id) values (%s) "
                "on conflict (user_id) do update set status = 'active'",
                (user_id,),
            )
        self.run("set local role saas_platform_admin")
        self.run("select set_config('request.jwt.claims', %s, true)", (json.dumps({"sub": str(user_id)}),))

    def reset(self):
        self.run("reset role")
        self.run("select set_config('app.tenant_id', '', true)")
        self.run("select set_config('request.jwt.claims', '', true)")

    # ---- rows (created as the migration-level role) ----------------------------
    def member(self, tenant_id, role="staff", status="active"):
        user = str(uuid.uuid4())
        self.run(
            "insert into public.tenant_users (tenant_id, user_id, role, status) values (%s, %s, %s, %s)",
            (tenant_id, user, role, status),
        )
        return user

    def handover(self, tenant_id=TENANT_ONE_ID, *, worker=True, status="pending"):
        """Insert a pending row as app_backend, then move it to ``status`` through legal steps."""
        self.as_backend(tenant_id)
        hid = str(self.one(
            "insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key,"
            " dedupe_key, reason, notify_by_worker)"
            " values (%s, %s, 'Cake', %s, %s, 'unlisted_product', %s) returning id",
            (tenant_id, "2547" + uuid.uuid4().hex[:8], "cake-" + uuid.uuid4().hex[:6],
             "dk-" + uuid.uuid4().hex, worker),
        )[0])
        if status == "pending":
            pass
        elif not worker:
            self.run("update public.handover_requests set status = %s where id = %s", (status, hid))
        elif status in ("notifying", "notified", "failed", "uncertain"):
            token = self.claim(hid)
            if status != "notifying":
                self.outcome(hid, token, status)
        elif status in ("in_progress", "resolved"):
            self.run("update public.handover_requests set status = %s where id = %s", (status, hid))
        else:  # pragma: no cover
            raise AssertionError(status)
        self.reset()
        return hid

    def claim(self, hid, token=None, *, generation_step=1):
        token = token or str(uuid.uuid4())
        n = self.run(
            "update public.handover_requests set status = 'notifying', notify_claim_token = %s,"
            " notify_claim_generation = notify_claim_generation + %s,"
            " notify_claim_expires_at = clock_timestamp() + interval '60 seconds'"
            " where id = %s and status = 'pending' and notify_by_worker and notify_claim_token is null",
            (token, generation_step, hid),
        )
        return token if n == 1 else None

    def outcome(self, hid, witness, status, *, where_token=None):
        extra = {
            "notified": ", notified_at = now(), notification_target = 'staff', attempts = attempts + 1",
            "failed": ", attempts = attempts + 1, notification_error = 'definite failure'",
            "uncertain": "",
        }[status]
        where = " and notify_claim_token = %s" if where_token else ""
        params = [status, witness, hid] + ([where_token] if where_token else [])
        return self.run(
            "update public.handover_requests set status = %s, notify_outcome_token = %s,"
            " notify_claim_token = null, notify_claim_expires_at = null" + extra +
            " where id = %s" + where,
            params,
        )

    def row(self, hid):
        self.reset()
        self.cur.execute("select * from public.handover_requests where id = %s", (hid,))
        cols = [d.name for d in self.cur.description]
        values = self.cur.fetchone()
        return dict(zip(cols, values)) if values else None

    def action(self, tenant_id, hid, user, kind, action, from_status, to_status, *, ack=False,
               reason="staff checked the chat"):
        return str(self.one(
            "insert into public.handover_staff_actions (tenant_id, handover_id, actor_user_id, actor_kind,"
            " action, from_status, to_status, reason, duplicate_risk_acknowledged)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
            (tenant_id, hid, user, kind, action, from_status, to_status, reason, ack),
        )[0])

    def transition(self, hid, status, action_id, *, adopt=False):
        return self.run(
            "update public.handover_requests set status = %s, last_staff_action_id = %s"
            + (", notify_by_worker = true" if adopt else "") +
            " where id = %s and tenant_id = app.current_tenant_id()",
            (status, action_id, hid),
        )


def _sqlstate(error):
    return getattr(error, "sqlstate", None)


class _DbTest(SaasDatabaseTestCase):
    def setUp(self):
        self.db = _Db()

    def tearDown(self):
        self.db.close()

    def assertFails(self, error, sqlstate=None, contains=None):
        self.assertIsNotNone(error, "statement unexpectedly succeeded")
        if sqlstate:
            self.assertEqual(_sqlstate(error), sqlstate, str(error))
        if contains:
            self.assertIn(contains, str(error))

    def assertSucceeds(self, error):
        self.assertIsNone(error, str(error))

    def staff_requeue(self, hid, user, from_status, *, kind="tenant_staff", ack=False, tenant=TENANT_ONE_ID):
        """ST-1/ST-2 through the tenant path, in one savepoint; returns (error, action_id)."""
        out = {}

        def go():
            self.db.as_backend(tenant, user)
            out["a"] = self.db.action(tenant, hid, user, kind, "requeue", from_status, "pending", ack=ack)
            out["n"] = self.db.transition(hid, "pending", out["a"])
        return self.db.fails(go), out


# =====================================================================================
# Structure, permissions and EPA-O1
# =====================================================================================
class StructureTests(_DbTest):
    def test_app_backend_has_exactly_select_insert_update_on_handover_requests(self):
        privs = {p: self.db.one("select has_table_privilege('app_backend', 'public.handover_requests', %s)", (p,))[0]
                 for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")}
        self.assertEqual(privs, {"SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": False, "TRUNCATE": False})

    def test_no_exposed_or_platform_role_holds_delete(self):
        for role in ("anon", "authenticated", "service_role", "saas_platform_admin", "saas_platform_provisioner"):
            if self.db.one("select 1 from pg_roles where rolname = %s", (role,)) is None:
                continue
            self.assertFalse(
                self.db.one("select has_table_privilege(%s, 'public.handover_requests', 'DELETE')", (role,))[0], role)

    def test_staff_actions_table_rls_and_grants(self):
        rls = self.db.one("select relrowsecurity, relforcerowsecurity from pg_class where oid = 'public.handover_staff_actions'::regclass")
        self.assertEqual(rls, (True, True))
        for role, expected in (("app_backend", {"SELECT", "INSERT"}),
                               ("saas_platform_provisioner", {"SELECT", "INSERT"}),
                               ("saas_platform_admin", set()), ("anon", set()), ("authenticated", set()),
                               ("service_role", set()), ("authenticator", set())):
            if self.db.one("select 1 from pg_roles where rolname = %s", (role,)) is None:
                continue
            maintain = ("MAINTAIN",) if self.db.one("select current_setting('server_version_num')::int >= 170000")[0] else ()
            held = {p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER") + maintain
                    if self.db.one("select has_table_privilege(%s, 'public.handover_staff_actions', %s)", (role, p))[0]}
            self.assertEqual(held, expected, role)

    def test_no_definer_reachable_by_app_backend_deletes_handover_rows(self):
        rows = self.db.all(
            "select p.oid::regprocedure::text from pg_proc p join pg_namespace n on n.oid = p.pronamespace"
            " where p.prosecdef and has_function_privilege('app_backend', p.oid, 'EXECUTE')"
            " and p.prosrc ~* 'delete\\s+from\\s+(public\\.)?handover_requests'")
        self.assertEqual(rows, [])

    def test_epa_o1_no_role_but_the_owner_executes_trigger_functions(self):
        for fn in EPA_FUNCTIONS:
            grantees = self.db.all(
                "select coalesce(r.rolname, 'PUBLIC') from pg_proc p"
                " cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x"
                " left join pg_roles r on r.oid = x.grantee"
                " where p.oid = %s::regprocedure and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner",
                (fn,))
            self.assertEqual(grantees, [], fn)
            for role in ("app_backend", "saas_platform_admin", "saas_platform_provisioner", "authenticated", "anon"):
                if self.db.one("select 1 from pg_roles where rolname = %s", (role,)) is None:
                    continue
                self.assertFalse(self.db.one("select has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))[0], (role, fn))

    def test_trigger_functions_are_invoker_with_pinned_search_path(self):
        for fn in EPA_FUNCTIONS[7:]:
            secdef, config = self.db.one("select prosecdef, proconfig from pg_proc where oid = %s::regprocedure", (fn,))
            self.assertFalse(secdef, fn)
            self.assertEqual(config, ["search_path=pg_catalog, pg_temp"], fn)

    def test_platform_function_ownership_and_execute(self):
        fn = f"{PLATFORM_FN}(uuid, uuid, text, text, text)"
        owner, secdef, config = self.db.one(
            "select pg_get_userbyid(proowner), prosecdef, proconfig from pg_proc where oid = %s::regprocedure", (fn,))
        self.assertEqual((owner, secdef, config), ("saas_platform_provisioner", True, ["search_path=pg_catalog, pg_temp"]))
        for role, expected in (("saas_platform_admin", True), ("app_backend", False), ("authenticated", False), ("anon", False)):
            if self.db.one("select 1 from pg_roles where rolname = %s", (role,)) is None:
                continue
            self.assertEqual(self.db.one("select has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))[0], expected, role)

    def test_provisioner_access_is_column_limited(self):
        for column, select_expected, update_expected in (
                ("id", True, False), ("tenant_id", True, False), ("status", True, True),
                ("notify_by_worker", True, True), ("last_staff_action_id", False, True),
                ("notification_target", False, False), ("details", False, False), ("notify_claim_token", False, False)):
            sel = self.db.one("select has_column_privilege('saas_platform_provisioner', 'public.handover_requests', %s, 'SELECT')", (column,))[0]
            upd = self.db.one("select has_column_privilege('saas_platform_provisioner', 'public.handover_requests', %s, 'UPDATE')", (column,))[0]
            self.assertEqual((sel, upd), (select_expected, update_expected), column)
        for p in ("INSERT", "DELETE", "TRUNCATE"):
            self.assertFalse(self.db.one("select has_table_privilege('saas_platform_provisioner', 'public.handover_requests', %s)", (p,))[0], p)

    def test_partial_indexes_and_claim_scan_uses_them(self):
        defs = dict(self.db.all("select indexname, indexdef from pg_indexes where tablename = 'handover_requests'"))
        self.assertIn("WHERE ((status = 'pending'::text) AND notify_by_worker)", defs["handover_requests_notify_pending_idx"])
        self.assertIn("WHERE (status = 'notifying'::text)", defs["handover_requests_notify_expiry_idx"])
        self.db.run("set local enable_seqscan = off")
        plan = "\n".join(r[0] for r in self.db.all(
            "explain select id from public.handover_requests where tenant_id = %s and status = 'pending'"
            " and notify_by_worker order by created_at limit 5", (TENANT_ONE_ID,)))
        self.assertIn("handover_requests_notify_pending_idx", plan)

    def test_legacy_rows_satisfy_every_check(self):  # N5
        hid = self.db.handover(worker=False)
        row = self.db.row(hid)
        self.assertEqual((row["notify_by_worker"], row["notify_claim_generation"], row["notify_claim_token"]), (False, 0, None))
        names = [r[0] for r in self.db.all(
            "select conname from pg_constraint where conrelid = 'public.handover_requests'::regclass and not convalidated")]
        self.assertEqual(names, [])


# =====================================================================================
# Insert guard (DV-3) and the J6 automatic lifecycle
# =====================================================================================
class LifecycleTests(_DbTest):
    def test_worker_row_must_be_created_pending_without_claim_state(self):
        self.db.as_backend(TENANT_ONE_ID)
        base = ("insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key, dedupe_key,"
                " reason, notify_by_worker, status{extra_cols}) values (%s, '254711', 'Cake', %s, %s, 'unlisted_product',"
                " true, %s{extra_vals})")
        for status, cols, vals in (("notified", "", ""), ("pending", ", notify_claim_generation", ", 3"),
                                   ("pending", ", last_staff_action_id", f", '{uuid.uuid4()}'"),
                                   ("pending", ", notify_outcome_token", f", '{uuid.uuid4()}'")):
            err = self.db.fails(base.format(extra_cols=cols, extra_vals=vals),
                                (TENANT_ONE_ID, uuid.uuid4().hex, uuid.uuid4().hex, status))
            self.assertFails(err, "23514")

    def test_n2_worker_row_is_claimed_once_and_ends_notified(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        token = self.db.claim(hid)
        self.assertIsNotNone(token)
        self.assertIsNone(self.db.claim(hid), "a second claim must see 0 rows")
        self.assertEqual(self.db.outcome(hid, token, "notified", where_token=token), 1)
        row = self.db.row(hid)
        self.assertEqual((row["status"], row["notify_claim_generation"], row["notify_claim_token"], row["notify_outcome_token"]),
                         ("notified", 1, None, uuid.UUID(token)))
        self.assertIsNotNone(row["notified_at"])
        self.assertEqual(row["notification_target"], "staff")

    def test_claim_requires_fresh_token_generation_step_and_expiry(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails(lambda: self.db.claim(hid, generation_step=2)), "23514")
        self.assertFails(self.db.fails(lambda: self.db.claim(hid, generation_step=0)), "23514")
        self.assertFails(self.db.fails(
            "update public.handover_requests set status = 'notifying', notify_claim_token = gen_random_uuid(),"
            " notify_claim_generation = notify_claim_generation + 1 where id = %s", (hid,)), "23514")

    def test_definite_failure_counts_the_attempt_and_is_never_retried_automatically(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        token = self.db.claim(hid)
        # attempts must be incremented on failed
        self.assertFails(self.db.fails(
            "update public.handover_requests set status = 'failed', notify_outcome_token = %s,"
            " notify_claim_token = null, notify_claim_expires_at = null where id = %s", (token, hid)), "23514")
        self.assertEqual(self.db.outcome(hid, token, "failed"), 1)
        self.db.as_backend(TENANT_ONE_ID)
        self.assertIsNone(self.db.claim(hid))  # status is failed: the claim predicate sees nothing
        self.assertFails(self.db.fails(
            "update public.handover_requests set status = 'notifying', notify_claim_token = gen_random_uuid(),"
            " notify_claim_generation = notify_claim_generation + 1,"
            " notify_claim_expires_at = now() + interval '1 minute' where id = %s", (hid,)), "23514")
        self.assertEqual(self.db.row(hid)["attempts"], 1)

    def test_w1_stale_claimant_is_rejected_by_the_database(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        old = self.db.claim(hid)
        self.assertEqual(self.db.outcome(hid, old, "uncertain"), 1)      # holder reports uncertain
        err, _ = self.staff_requeue(hid, staff, "uncertain", ack=True)   # ST-2
        self.assertSucceeds(err)
        self.db.as_backend(TENANT_ONE_ID)
        new = self.db.claim(hid)
        self.assertIsNotNone(new)
        # The stale claimant, without its own WHERE predicate, is refused by the witness rule ...
        self.assertFails(self.db.fails(lambda: self.db.outcome(hid, old, "notified")), "23514", "witness")
        # ... and with its predicate it sees 0 rows.
        self.assertEqual(self.db.outcome(hid, old, "notified", where_token=old), 0)
        self.assertEqual(self.db.row(hid)["status"], "notifying")

    def test_outcome_with_a_foreign_witness_is_rejected(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        self.db.claim(hid)
        for status in ("notified", "failed", "uncertain"):
            self.assertFails(self.db.fails(lambda s=status: self.db.outcome(hid, str(uuid.uuid4()), s)), "23514")

    def test_a_claim_cannot_be_extended_or_released_without_an_outcome(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        token = self.db.claim(hid)
        self.assertFails(self.db.fails(
            "update public.handover_requests set notify_claim_expires_at = now() + interval '1 hour' where id = %s", (hid,)), "23514")
        self.assertFails(self.db.fails(
            "update public.handover_requests set status = 'pending', notify_claim_token = null,"
            " notify_claim_expires_at = null where id = %s", (hid,)), "23514")
        self.assertFails(self.db.fails(
            "update public.handover_requests set status = 'in_progress', notify_claim_token = null,"
            " notify_claim_expires_at = null where id = %s", (hid,)), "23514")
        # recording that the provider call started is allowed for the holder
        self.assertEqual(self.db.run(
            "update public.handover_requests set notify_dispatched_at = now() where id = %s and notify_claim_token = %s",
            (hid, token)), 1)

    def test_uncertain_is_never_left_automatically(self):
        hid = self.db.handover(status="uncertain")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertIsNone(self.db.claim(hid))
        for sql in ("update public.handover_requests set status = 'pending' where id = %s",
                    "update public.handover_requests set status = 'notified', notified_at = now() where id = %s",
                    "update public.handover_requests set status = 'failed', attempts = attempts + 1 where id = %s"):
            self.assertFails(self.db.fails(sql, (hid,)), "23514")

    # ---- review fixes F2 / F6 (added after the independent review) -------------------
    def _short_claim(self, hid, seconds):
        token = str(uuid.uuid4())
        self.assertEqual(self.db.run(
            "update public.handover_requests set status = 'notifying', notify_claim_token = %s,"
            " notify_claim_generation = notify_claim_generation + 1,"
            " notify_claim_expires_at = clock_timestamp() + make_interval(secs => %s)"
            " where id = %s and status = 'pending'", (token, seconds, hid)), 1)
        return token

    RECOVER = ("update public.handover_requests set status = %s, notify_claim_token = null,"
               " notify_claim_expires_at = null{extra} where id = %s")

    def test_f2_expiry_recovery_needs_an_expired_claim_and_reaches_only_uncertain(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        # OpenAI review B1-5: a 2 s claim leaves a wide margin for the "before expiry" check on a
        # slow machine (it could only fail falsely, never pass falsely).
        released = self._short_claim(hid, 2.0)
        # before expiry: recovery without the witness is refused
        self.assertFails(self.db.fails(self.RECOVER.format(extra=""), ("uncertain", hid)), "23514", "witness")
        time.sleep(2.3)
        # after expiry: never to notified or failed without the witness
        self.assertFails(self.db.fails(self.RECOVER.format(extra=", notified_at = now()"), ("notified", hid)), "23514")
        self.assertFails(self.db.fails(self.RECOVER.format(extra=", attempts = attempts + 1"), ("failed", hid)), "23514")
        # nor may recovery forge a witness value of its own
        self.assertFails(self.db.fails(self.RECOVER.format(extra=", notify_outcome_token = gen_random_uuid()"),
                                       ("uncertain", hid)), "23514")
        self.assertEqual(self.db.run(self.RECOVER.format(extra=""), ("uncertain", hid)), 1)
        row = self.db.row(hid)
        self.assertEqual((row["status"], row["notify_claim_token"], str(row["notify_outcome_token"])),
                         ("uncertain", None, released))

    def test_n1_released_token_cannot_be_reused_after_recovery(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        stale = self._short_claim(hid, 0.2)
        time.sleep(0.3)
        self.assertEqual(self.db.run(self.RECOVER.format(extra=""), ("uncertain", hid)), 1)
        err, _ = self.staff_requeue(hid, staff, "uncertain", ack=True)
        self.assertSucceeds(err)
        self.db.as_backend(TENANT_ONE_ID)
        # the next claim may not reuse the released token ...
        self.assertFails(self.db.fails(lambda: self.db.claim(hid, stale)), "23514")
        fresh = self.db.claim(hid)
        self.assertIsNotNone(fresh)
        # ... so the restarted generation-1 claimant cannot write the generation-2 outcome.
        self.assertFails(self.db.fails(lambda: self.db.outcome(hid, stale, "notified")), "23514", "witness")
        self.assertEqual(self.db.outcome(hid, stale, "notified", where_token=stale), 0)

    def test_f2_expired_holder_may_still_report_until_recovered(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        token = self._short_claim(hid, 0.2)
        time.sleep(0.3)
        self.assertEqual(self.db.outcome(hid, token, "notified"), 1)

    def test_f6_claim_expiry_must_be_finite_and_in_the_future(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        for expiry in ("'infinity'::timestamptz", "clock_timestamp() - interval '1 second'"):
            self.assertFails(self.db.fails(
                "update public.handover_requests set status = 'notifying', notify_claim_token = gen_random_uuid(),"
                " notify_claim_generation = notify_claim_generation + 1, notify_claim_expires_at = " + expiry +
                " where id = %s", (hid,)), "23514")

    def test_late_provider_evidence_is_evidence_only_and_written_once(self):
        hid = self.db.handover(status="uncertain")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertEqual(self.db.run(
            "update public.handover_requests set late_provider_message_id = 'wamid.late',"
            " late_provider_message_id_at = now() where id = %s", (hid,)), 1)
        self.assertEqual(self.db.row(hid)["status"], "uncertain")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails(
            "update public.handover_requests set late_provider_message_id = 'wamid.other',"
            " late_provider_message_id_at = now() where id = %s", (hid,)), "23514")
        notified = self.db.handover(status="notified")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails(
            "update public.handover_requests set late_provider_message_id = 'wamid.late',"
            " late_provider_message_id_at = now() where id = %s", (notified,)), "23514")

    def test_n4_notify_by_worker_cannot_be_cleared(self):
        hid = self.db.handover()
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails(
            "update public.handover_requests set notify_by_worker = false where id = %s", (hid,)), "23514")

    def test_trigger_isolation_non_notification_columns_pass_in_every_state(self):
        # Stand-in for the future 0049 fallback-ledger columns.
        self.db.run("alter table public.handover_requests add column fallback_ack_episode_test integer")
        self.db.run("grant update (fallback_ack_episode_test) on public.handover_requests to app_backend")
        for status in ("pending", "notifying", "notified", "failed", "uncertain", "in_progress", "resolved"):
            hid = self.db.handover(status=status)
            self.db.as_backend(TENANT_ONE_ID)
            self.assertSucceeds(self.db.fails(
                "update public.handover_requests set details = '{\"note\": 1}', customer_name = 'Ann',"
                " notification_error = notification_error, fallback_ack_episode_test = 7 where id = %s", (hid,)))
        for status in ("pending", "failed", "notified"):
            hid = self.db.handover(worker=False, status=status)
            self.db.as_backend(TENANT_ONE_ID)
            self.assertSucceeds(self.db.fails(
                "update public.handover_requests set fallback_ack_episode_test = 1 where id = %s", (hid,)))

    def test_staff_handling_of_worker_rows_is_unchanged(self):
        for start in ("pending", "notified", "failed", "uncertain"):
            hid = self.db.handover(status=start)
            self.db.as_backend(TENANT_ONE_ID)
            self.assertSucceeds(self.db.fails("update public.handover_requests set status = 'in_progress' where id = %s", (hid,)))
            self.assertSucceeds(self.db.fails("update public.handover_requests set status = 'resolved' where id = %s", (hid,)))


# =====================================================================================
# Legacy rows (8406072 compatibility)
# =====================================================================================
class LegacyTests(_DbTest):
    def test_n1_legacy_rows_are_never_claimed(self):
        for status in ("pending", "failed"):
            hid = self.db.handover(worker=False, status=status)
            self.db.as_backend(TENANT_ONE_ID)
            self.assertIsNone(self.db.claim(hid))
            self.assertFails(self.db.fails(
                "update public.handover_requests set status = 'notifying', notify_claim_token = gen_random_uuid(),"
                " notify_claim_generation = 1, notify_claim_expires_at = now() + interval '1 minute' where id = %s",
                (hid,)), "23514")

    def test_at14_legacy_transitions_used_by_8406072_still_work(self):
        # 8406072: mark_notified / mark_failed / renotify (failed -> notified) / set_status, with
        # tenant context only and no user identity.
        for start, sql in (
                ("pending", "update public.handover_requests set status = 'notified', notification_target = 't',"
                            " notification_error = null, attempts = attempts + 1, notified_at = now()"
                            " where tenant_id = app.current_tenant_id() and id = %s"),
                ("pending", "update public.handover_requests set status = 'failed', notification_error = 'x',"
                            " attempts = attempts + 1 where tenant_id = app.current_tenant_id() and id = %s"),
                ("failed", "update public.handover_requests set status = 'notified', notified_at = now()"
                           " where tenant_id = app.current_tenant_id() and id = %s")):
            hid = self.db.handover(worker=False, status=start)
            self.db.as_backend(TENANT_ONE_ID)
            self.assertEqual(self.db.run(sql, (hid,)), 1)
        for target in ("pending", "in_progress", "resolved", "pending"):
            hid = self.db.handover(worker=False, status="resolved")
            self.db.as_backend(TENANT_ONE_ID)
            self.assertEqual(self.db.run(
                "update public.handover_requests set status = %s, resolved_at = case when %s = 'resolved' then now() else null end"
                " where tenant_id = app.current_tenant_id() and id = %s returning id", (target, target, hid)), 1)

    def test_legacy_rows_cannot_receive_worker_state(self):
        hid = self.db.handover(worker=False, status="failed")
        self.db.as_backend(TENANT_ONE_ID)
        for sql in ("update public.handover_requests set late_provider_message_id = 'w', late_provider_message_id_at = now() where id = %s",
                    "update public.handover_requests set notify_claim_generation = 1 where id = %s",
                    f"update public.handover_requests set last_staff_action_id = '{uuid.uuid4()}' where id = %s",
                    f"update public.handover_requests set notify_outcome_token = '{uuid.uuid4()}' where id = %s",
                    "update public.handover_requests set status = 'uncertain' where id = %s"):
            self.assertFails(self.db.fails(sql, (hid,)), "23514")

    def test_legacy_adoption_only_from_failed_with_an_action(self):
        hid = self.db.handover(worker=False)  # pending
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails(
            "update public.handover_requests set notify_by_worker = true where id = %s", (hid,)), "23514")
        failed = self.db.handover(worker=False, status="failed")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails(
            "update public.handover_requests set notify_by_worker = true, status = 'pending' where id = %s", (failed,)), "23514")


# =====================================================================================
# Tenant staff path (AT-1..AT-7, AT-13, A1)
# =====================================================================================
class TenantStaffTests(_DbTest):
    def test_at1_st1_requeue_failed_by_active_staff_then_one_claim(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        err, out = self.staff_requeue(hid, staff, "failed")
        self.assertSucceeds(err)
        self.assertEqual(out["n"], 1)
        row = self.db.row(hid)
        self.assertEqual((row["status"], str(row["last_staff_action_id"])), ("pending", out["a"]))
        action = self.db.one("select actor_kind, actor_user_id::text, action, from_status, to_status,"
                             " xact_id = pg_current_xact_id() from public.handover_staff_actions where id = %s", (out["a"],))
        self.assertEqual(action, ("tenant_staff", staff, "requeue", "failed", "pending", True))
        self.db.as_backend(TENANT_ONE_ID)
        self.assertIsNotNone(self.db.claim(hid))
        self.assertIsNone(self.db.claim(hid))

    def test_owner_actor_kind(self):
        owner = self.db.member(TENANT_ONE_ID, "owner")
        hid = self.db.handover(status="failed")
        err, _ = self.staff_requeue(hid, owner, "failed", kind="tenant_owner")
        self.assertSucceeds(err)
        hid2 = self.db.handover(status="failed")
        err, _ = self.staff_requeue(hid2, owner, "failed", kind="tenant_staff")
        self.assertFails(err, "42501")

    def test_at2_without_claims(self):
        hid = self.db.handover(status="failed")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails(lambda: self.db.action(
            TENANT_ONE_ID, hid, str(uuid.uuid4()), "tenant_staff", "requeue", "failed", "pending")), "42501")

    def test_at3_member_of_another_tenant(self):
        other = self.db.member(TENANT_TWO_ID, "owner")
        hid = self.db.handover(status="failed")
        err, _ = self.staff_requeue(hid, other, "failed", kind="tenant_owner")
        self.assertFails(err, "42501")

    def test_at4_inactive_membership(self):
        for status in ("invited", "disabled"):
            user = self.db.member(TENANT_ONE_ID, "staff", status)
            hid = self.db.handover(status="failed")
            err, _ = self.staff_requeue(hid, user, "failed")
            self.assertFails(err, "42501")

    def test_at5_caller_supplied_actor(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        other = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        self.db.as_backend(TENANT_ONE_ID, staff)
        self.assertFails(self.db.fails(lambda: self.db.action(
            TENANT_ONE_ID, hid, other, "tenant_staff", "requeue", "failed", "pending")), "42501")

    def test_a1_tenant_context_mismatch_and_cross_tenant(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        theirs = self.db.handover(TENANT_TWO_ID, status="failed")
        # context tenant one, row of tenant two: the action insert fails RLS / actor checks,
        self.db.as_backend(TENANT_ONE_ID, staff)
        self.assertFails(self.db.fails(lambda: self.db.action(
            TENANT_TWO_ID, theirs, staff, "tenant_staff", "requeue", "failed", "pending")), "42501")
        # and the row is invisible to the update.
        self.db.as_backend(TENANT_ONE_ID, staff)
        self.assertEqual(self.db.run("update public.handover_requests set status = 'pending' where id = %s", (theirs,)), 0)
        self.assertEqual(self.db.row(theirs)["status"], "failed")

    def test_b2_2_app_backend_cannot_read_another_tenants_handover_or_action_rows(self):
        # OpenAI review B1-2/B2-2: explicit cross-tenant SELECT by app_backend in tenant context.
        owner_two = self.db.member(TENANT_TWO_ID, "owner")
        theirs = self.db.handover(TENANT_TWO_ID, status="failed")
        err, out = self.staff_requeue(theirs, owner_two, "failed", kind="tenant_owner", tenant=TENANT_TWO_ID)
        self.assertSucceeds(err)
        mine = self.db.handover(TENANT_ONE_ID)
        count = "select count(*) from public.{} where {} = %s"
        self.db.reset()  # migration-level role: both rows exist
        self.assertEqual(self.db.one(count.format("handover_staff_actions", "id"), (out["a"],))[0], 1)
        self.db.as_backend(TENANT_ONE_ID)
        self.assertEqual(self.db.one(count.format("handover_requests", "id"), (theirs,))[0], 0)
        self.assertEqual(self.db.one(count.format("handover_requests", "tenant_id"), (TENANT_TWO_ID,))[0], 0)
        self.assertEqual(self.db.one(count.format("handover_staff_actions", "id"), (out["a"],))[0], 0)
        self.assertEqual(self.db.one(count.format("handover_staff_actions", "tenant_id"), (TENANT_TWO_ID,))[0], 0)
        self.assertEqual(self.db.one(count.format("handover_requests", "id"), (mine,))[0], 1)  # control
        self.db.as_backend(TENANT_TWO_ID)  # control: the owning tenant sees both
        self.assertEqual(self.db.one(count.format("handover_requests", "id"), (theirs,))[0], 1)
        self.assertEqual(self.db.one(count.format("handover_staff_actions", "id"), (out["a"],))[0], 1)

    def test_at6_update_needs_a_matching_same_transaction_action(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        other = self.db.handover(status="failed")
        # (a) no action row
        self.db.as_backend(TENANT_ONE_ID, staff)
        self.assertFails(self.db.fails("update public.handover_requests set status = 'pending' where id = %s", (hid,)), "23514")
        # (b) an action row of another transaction (forged with triggers bypassed by the owner)
        self.db.reset()
        self.db.run("set local session_replication_role = replica")
        forged = str(self.db.one(
            "insert into public.handover_staff_actions (tenant_id, handover_id, actor_user_id, actor_kind, action,"
            " from_status, to_status, reason, xact_id) values (%s, %s, %s, 'tenant_staff', 'requeue', 'failed',"
            " 'pending', 'forged row', '1'::xid8) returning id", (TENANT_ONE_ID, hid, staff))[0])
        self.db.run("set local session_replication_role = origin")
        self.db.as_backend(TENANT_ONE_ID, staff)
        self.assertFails(self.db.fails(lambda: self.db.transition(hid, "pending", forged)), "23514")
        # (c) an action row for another handover
        def other_handover():
            self.db.as_backend(TENANT_ONE_ID, staff)
            a = self.db.action(TENANT_ONE_ID, other, staff, "tenant_staff", "requeue", "failed", "pending")
            self.db.transition(hid, "pending", a)
        self.assertFails(self.db.fails(other_handover), "23514")
        # (d) wrong action / wrong from-to
        for action, frm, to in (("confirm_delivered", "failed", "pending"), ("requeue", "uncertain", "pending"),
                                ("requeue", "failed", "notified")):
            def wrong(action=action, frm=frm, to=to):
                self.db.as_backend(TENANT_ONE_ID, staff)
                a = self.db.action(TENANT_ONE_ID, hid, staff, "tenant_staff", action, frm, to)
                self.db.transition(hid, "pending", a)
            self.assertFails(self.db.fails(wrong), "23514")
        self.assertEqual(self.db.row(hid)["status"], "failed")

    def test_an_action_row_cannot_be_reused(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        err, out = self.staff_requeue(hid, staff, "failed")
        self.assertSucceeds(err)
        # the worker claims and fails again; a second re-queue must not reuse the first action
        self.db.as_backend(TENANT_ONE_ID)
        token = self.db.claim(hid)
        self.assertEqual(self.db.outcome(hid, token, "failed"), 1)
        self.db.as_backend(TENANT_ONE_ID, staff)
        self.assertFails(self.db.fails(lambda: self.db.transition(hid, "pending", out["a"])), "23514")
        # a fresh action works
        err, _ = self.staff_requeue(hid, staff, "failed")
        self.assertSucceeds(err)

    def test_at7_requeue_of_notified_in_progress_resolved_is_rejected(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        for status in ("notified", "in_progress", "resolved", "pending"):
            hid = self.db.handover(status=status)
            err, _ = self.staff_requeue(hid, staff, status)
            self.assertFails(err, "23514")

    def test_st2_requires_duplicate_acknowledgement(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="uncertain")
        err, _ = self.staff_requeue(hid, staff, "uncertain", ack=False)
        self.assertFails(err, "23514")
        err, _ = self.staff_requeue(hid, staff, "uncertain", ack=True)
        self.assertSucceeds(err)

    def test_f3_requeue_is_refused_once_late_provider_evidence_exists(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="uncertain")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertEqual(self.db.run(
            "update public.handover_requests set late_provider_message_id = 'wamid.late',"
            " late_provider_message_id_at = now() where id = %s", (hid,)), 1)
        err, _ = self.staff_requeue(hid, staff, "uncertain", ack=True)
        self.assertFails(err, "23514", "confirm delivery")

        def confirm():
            self.db.as_backend(TENANT_ONE_ID, staff)
            a = self.db.action(TENANT_ONE_ID, hid, staff, "tenant_staff", "confirm_delivered", "uncertain", "notified")
            self.db.transition(hid, "notified", a)
        self.assertSucceeds(self.db.fails(confirm))
        row = self.db.row(hid)
        self.assertEqual((row["status"], row["late_provider_message_id"]), ("notified", "wamid.late"))

    def test_st3_confirm_delivered(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="uncertain")
        def go():
            self.db.as_backend(TENANT_ONE_ID, staff)
            a = self.db.action(TENANT_ONE_ID, hid, staff, "tenant_staff", "confirm_delivered", "uncertain", "notified")
            self.db.transition(hid, "notified", a)
        self.assertSucceeds(self.db.fails(go))
        self.assertEqual(self.db.row(hid)["status"], "notified")

    def test_st4_legacy_adoption_by_staff(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(worker=False, status="failed")
        for ack, expected in ((False, "23514"), (True, None)):
            def go(ack=ack):
                self.db.as_backend(TENANT_ONE_ID, staff)
                a = self.db.action(TENANT_ONE_ID, hid, staff, "tenant_staff", "adopt_legacy_requeue", "failed", "pending", ack=ack)
                self.db.transition(hid, "pending", a, adopt=True)
            err = self.db.fails(go)
            if expected:
                self.assertFails(err, expected)
            else:
                self.assertSucceeds(err)
        row = self.db.row(hid)
        self.assertEqual((row["status"], row["notify_by_worker"]), ("pending", True))

    def test_a5_other_roles_cannot_record_or_perform_staff_transitions(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        self.db.reset()
        self.db.run("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
        self.db.run("select set_config('request.jwt.claims', %s, true)", (json.dumps({"sub": staff}),))
        # the migration-level role (table owner) is not an application actor
        self.assertFails(self.db.fails(lambda: self.db.action(
            TENANT_ONE_ID, hid, staff, "tenant_staff", "requeue", "failed", "pending")), "42501")

    def test_at13_staff_actions_are_append_only_for_every_role(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        err, out = self.staff_requeue(hid, staff, "failed")
        self.assertSucceeds(err)
        for role in ("app_backend", None, "saas_platform_provisioner"):
            for sql in ("update public.handover_staff_actions set reason = 'changed reason' where id = %s",
                        "delete from public.handover_staff_actions where id = %s"):
                def go(sql=sql, role=role):
                    self.db.reset()
                    if role:
                        self.db.run(f"set local role {role}")
                    self.db.run("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
                    self.db.run(sql, (out["a"],))
                self.assertFails(self.db.fails(go), "42501")
            def trunc(role=role):
                self.db.reset()
                if role:
                    self.db.run(f"set local role {role}")
                self.db.run("truncate public.handover_staff_actions")
            self.assertFails(self.db.fails(trunc), "42501")
        self.assertEqual(self.db.one("select count(*) from public.handover_staff_actions where id = %s", (out["a"],))[0], 1)

    def test_audit_time_is_the_database_clock(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        self.db.as_backend(TENANT_ONE_ID, staff)
        aid = str(self.db.one(
            "insert into public.handover_staff_actions (tenant_id, handover_id, actor_user_id, actor_kind, action,"
            " from_status, to_status, reason, created_at) values (%s, %s, %s, 'tenant_staff', 'requeue', 'failed',"
            " 'pending', 'backdated', '2001-01-01') returning id", (TENANT_ONE_ID, hid, staff))[0])
        self.assertGreater(self.db.one("select extract(year from created_at) from public.handover_staff_actions where id = %s", (aid,))[0], 2020)

    def test_f1_owner_deletion_cascades_through_staff_actions(self):
        staff = self.db.member(TENANT_ONE_ID, "staff")
        hid = self.db.handover(status="failed")
        err, out = self.staff_requeue(hid, staff, "failed")
        self.assertSucceeds(err)
        self.db.reset()
        # a direct delete stays refused even for the owner ...
        self.assertFails(self.db.fails("delete from public.handover_staff_actions where id = %s", (out["a"],)), "42501")

        # ... deleting the handover cascades, and so does whole-tenant deletion by the
        # privileged owner (requirement 4). Each scenario runs in its own savepoint that is
        # rolled back explicitly, so the second one still starts with the action row present.
        for sql, param in (("delete from public.handover_requests where id = %s", hid),
                           ("delete from public.tenants where id = %s", TENANT_ONE_ID)):
            self.db.run("savepoint del_scenario")
            try:
                self.assertEqual(self.db.one(
                    "select count(*) from public.handover_staff_actions where id = %s", (out["a"],))[0], 1)
                self.assertEqual(self.db.run(sql, (param,)), 1)
                self.assertEqual(self.db.one(
                    "select count(*) from public.handover_staff_actions where id = %s", (out["a"],))[0], 0)
            finally:
                self.db.run("rollback to savepoint del_scenario")
        self.assertEqual(self.db.one("select count(*) from public.handover_staff_actions where id = %s", (out["a"],))[0], 1)

    def test_backend_delete_is_refused_and_lifecycle_unchanged(self):
        hid = self.db.handover(status="failed")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails("delete from public.handover_requests where id = %s", (hid,)), "42501")
        self.assertEqual(self.db.row(hid)["status"], "failed")


# =====================================================================================
# Platform-administrator path (AT-8..AT-12, A2)
# =====================================================================================
class PlatformPathTests(_DbTest):
    ADMIN = "f0000000-0000-4000-8000-0000000047a1"

    def call(self, tenant, hid, action, reason="checked with staff", confirmation=None, *, admin=None, register=True):
        self.db.as_platform(admin or self.ADMIN, register=register)
        return self.db.one(f"select {PLATFORM_FN}(%s, %s, %s, %s, %s)", (tenant, hid, action, reason, confirmation))[0]

    def test_at8_requeue_confirm_and_uncertain_requeue(self):
        failed = self.db.handover(status="failed")
        aid = self.call(TENANT_ONE_ID, failed, "requeue")
        row = self.db.row(failed)
        self.assertEqual((row["status"], row["last_staff_action_id"]), ("pending", aid))
        self.assertEqual(self.db.one(
            "select actor_kind, actor_user_id::text, action, duplicate_risk_acknowledged from public.handover_staff_actions where id = %s",
            (aid,)), ("platform_admin", self.ADMIN, "requeue", False))
        unc = self.db.handover(status="uncertain")
        self.assertFails(self.db.fails(lambda: self.call(TENANT_ONE_ID, unc, "requeue")), "22023")
        self.assertIsNotNone(self.call(TENANT_ONE_ID, unc, "requeue", confirmation=CONFIRM))
        self.assertEqual(self.db.row(unc)["status"], "pending")
        unc2 = self.db.handover(status="uncertain")
        self.call(TENANT_ONE_ID, unc2, "confirm_delivered")
        self.assertEqual(self.db.row(unc2)["status"], "notified")

    def test_at9_non_admin_and_app_backend_are_refused(self):
        hid = self.db.handover(status="failed")
        self.assertFails(self.db.fails(lambda: self.call(TENANT_ONE_ID, hid, "requeue", admin=str(uuid.uuid4()), register=False)), "42501")
        def as_backend():
            self.db.as_backend(TENANT_ONE_ID, self.db.member(TENANT_ONE_ID, "owner"))
            self.db.one(f"select {PLATFORM_FN}(%s, %s, 'requeue', 'reason text', null)", (TENANT_ONE_ID, hid))
        self.assertFails(self.db.fails(as_backend), "42501")
        self.assertEqual(self.db.row(hid)["status"], "failed")

    def test_at10_wrong_or_unknown_tenant_writes_nothing(self):
        hid = self.db.handover(status="failed")
        self.assertFails(self.db.fails(lambda: self.call(TENANT_TWO_ID, hid, "requeue")), "P0002")
        self.assertFails(self.db.fails(lambda: self.call(str(uuid.uuid4()), hid, "requeue")), "P0002")
        self.assertFails(self.db.fails(lambda: self.call(TENANT_ONE_ID, str(uuid.uuid4()), "requeue")), "P0002")
        self.db.reset()
        self.assertEqual(self.db.one("select count(*) from public.handover_staff_actions where handover_id = %s", (hid,))[0], 0)
        self.assertEqual(self.db.row(hid)["status"], "failed")

    def test_at11_legacy_adoption_then_one_claim_then_uncertain_is_not_retried(self):
        hid = self.db.handover(worker=False, status="failed")
        self.assertFails(self.db.fails(lambda: self.call(TENANT_ONE_ID, hid, "adopt_legacy_requeue")), "22023")
        aid = self.call(TENANT_ONE_ID, hid, "adopt_legacy_requeue", confirmation=CONFIRM)
        row = self.db.row(hid)
        self.assertEqual((row["status"], row["notify_by_worker"]), ("pending", True))
        self.assertTrue(self.db.one("select duplicate_risk_acknowledged from public.handover_staff_actions where id = %s", (aid,))[0])
        self.db.as_backend(TENANT_ONE_ID)
        token = self.db.claim(hid)
        self.assertIsNotNone(token)
        self.assertIsNone(self.db.claim(hid))
        self.assertEqual(self.db.outcome(hid, token, "uncertain"), 1)
        self.db.as_backend(TENANT_ONE_ID)
        self.assertIsNone(self.db.claim(hid))

    def test_a2_platform_renotify_of_notified_or_resolved_is_rejected(self):
        for status in ("notified", "resolved", "pending"):
            hid = self.db.handover(status=status)
            self.assertFails(self.db.fails(lambda h=hid: self.call(TENANT_ONE_ID, h, "requeue")), "23514")

    def test_invalid_action_and_reason(self):
        hid = self.db.handover(status="failed")
        self.assertFails(self.db.fails(lambda: self.call(TENANT_ONE_ID, hid, "delete")), "22023")
        self.assertFails(self.db.fails(lambda: self.call(TENANT_ONE_ID, hid, "requeue", reason="  ")), "22023")

    def test_at12_provisioner_policy_is_tenant_limited(self):
        theirs = self.db.handover(TENANT_TWO_ID, status="failed")
        self.db.reset()
        self.db.run(
            "create function app.t0047_probe(p uuid) returns bigint language plpgsql security definer"
            " set search_path = pg_catalog, pg_temp as $$ declare n bigint; begin"
            " perform set_config('app.tenant_id', %s, true);"
            " update public.handover_requests set status = 'pending' where id = p;"
            " get diagnostics n = row_count; return n; end $$" % ("'" + TENANT_ONE_ID + "'",))
        self.db.run("alter function app.t0047_probe(uuid) owner to saas_platform_provisioner")
        self.assertEqual(self.db.one("select app.t0047_probe(%s)", (theirs,))[0], 0)
        self.assertEqual(self.db.row(theirs)["status"], "failed")

    def test_platform_path_cannot_forge_another_actor(self):
        hid = self.db.handover(status="failed")
        self.db.as_platform(self.ADMIN)
        # saas_platform_admin has no table privileges at all.
        self.assertFails(self.db.fails(lambda: self.db.action(
            TENANT_ONE_ID, hid, self.ADMIN, "platform_admin", "requeue", "failed", "pending")), "42501")


# =====================================================================================
# E1: guards still fire for app_backend after the EPA-O1 revoke (0046 + 0047)
# =====================================================================================
class CascadeDeletionRegistryTests(_DbTest):
    """Review F10 / F1 residual: the staff-action audit may disappear only through a cascade, so
    no role other than the pinned owner of the chain tables (or a superuser) may hold a way to
    start one.

    History:
    - v2 (after DELTA_3 K2-K4): roles derived from the catalogue; functions scanned regardless
      of EXECUTE; dynamic SQL needs a reviewed pin.
    - v3 (after DELTA_4 R1-R6):
      * every function and procedure is scanned (R2: helpers called by a definer), using
        ``pg_get_functiondef``, which includes SQL-standard ``BEGIN ATOMIC`` bodies (R1),
        with comments removed (R6);
      * no rewrite rule other than a view's ``_RETURN`` may exist (R4);
      * every chain table has the pinned owner (R5);
      * no non-superuser role may be a member of that owner in any form (R3).
    - v5 (after DELTA_6 B5): the deletion scan also matches every view over the chain,
      invoker or not, because a definer deleting through any of them reaches the chain.
    - v4 (after DELTA_5 B1-B2):
      * the privilege check also covers every view that depends, directly or through other
        views, on a chain table and is not ``security_invoker`` (B1: such a view deletes
        with its owner's rights);
      * ``MERGE INTO`` a chain table is flagged like ``DELETE FROM`` (B2).
      Residual, by reviewer ruling: deliberately obfuscated identifiers (for example a
      Unicode-escaped table name, B3) are left to mandatory migration review.
    - v6 (after OpenAI review B1-1): the deletion scan accepts any schema qualifier, so a
      definer deleting through ``app.<view over the chain>`` is caught (B8).
    - v7 (after OpenAI review B2-1): names from ``pg_class.relname``; quoted identifiers
      containing dots or doubled quotes are matched (B9).
    Each negative fixture runs in a savepoint that is always rolled back."""

    EXPECTED_OWNER = "postgres"  # migration operator: a superuser locally; the non-superuser operator on Supabase
    # Roles the original F10 listed; the derived set must still contain every one that exists.
    KNOWN_ROLES = ("app_backend", "anon", "authenticated", "service_role", "saas_platform_admin",
                   "saas_platform_provisioner")
    # regprocedure -> md5(pg_get_functiondef). An entry is added only after review; any change to
    # the function breaks the pin.
    # S6-6 stage 6c (0048 SH3, ported hardening H3): these two guards run NO dynamic SQL. The word
    # matched is the string literal 'EXECUTE' in their ACL check
    # (x.privilege_type <> 'EXECUTE'); pinned so any later edit is reviewed again. PG17 = PG18.
    DYNAMIC_SQL_REVIEWED: dict = {
        "app.enforce_inbound_worker_gate()": "d69f21ade7014104189cfcd1ab4df5c7",
        "app.enforce_inbound_gate_census_insert()": "b7f8957d847ff167831ca65fa081687c",
    }
    USER_SCHEMAS = "n.nspname not in ('pg_catalog', 'information_schema') and n.nspname !~ '^pg_'"
    CASCADE_PARENTS = """
        with recursive chain(rel) as (
            select 'public.handover_staff_actions'::regclass
          union
            select c.confrelid::regclass from pg_constraint c join chain on c.conrelid = chain.rel
             where c.contype = 'f' and c.confdeltype = 'c')
        select rel::text from chain order by 1"""
    VIEW_CLOSURE = """
        with recursive deps(rel) as (
            select unnest(%s::regclass[])::oid
          union
            select v.oid from pg_depend d
              join pg_rewrite r on r.oid = d.objid and d.classid = 'pg_rewrite'::regclass
              join pg_class v on v.oid = r.ev_class and v.relkind in ('v', 'm')
              join deps on d.refclassid = 'pg_class'::regclass and d.refobjid = deps.rel
             where v.oid <> deps.rel)
        select c.oid::regclass::text from pg_class c join deps on deps.rel = c.oid
         where c.relkind in ('v', 'm')"""
    # every view over the chain, invoker or not: a definer function deleting through it reaches the chain (B5)
    DEPENDENT_VIEWS = VIEW_CLOSURE + """
         order by 1"""
    # views that run with their owner's rights: a DELETE grant on one reaches the chain (B1)
    DEFINER_VIEWS = VIEW_CLOSURE + """
           and not coalesce((select o.option_value::boolean from pg_options_to_table(c.reloptions) o
                              where o.option_name = 'security_invoker'), false)
         order by 1"""
    PRINCIPALS = """
        select r.rolname from pg_roles r
         where not r.rolsuper and r.rolname !~ '^pg_' and r.rolname <> %s
         order by 1"""
    FUNCTIONS = """
        select p.oid::regprocedure::text, pg_get_functiondef(p.oid)
          from pg_proc p join pg_namespace n on n.oid = p.pronamespace
         where """ + USER_SCHEMAS + """ and p.prokind in ('f', 'p')
         order by 1"""
    DYNAMIC = re.compile(r"\bexecute\b", re.I)

    @staticmethod
    def _strip_comments(src):
        return re.sub(r"--[^\n]*", " ", re.sub(r"/\*.*?\*/", " ", src, flags=re.S))

    def _chain(self):
        return [r[0] for r in self.db.all(self.CASCADE_PARENTS)]

    def _principals(self):
        return [r[0] for r in self.db.all(self.PRINCIPALS, (self.EXPECTED_OWNER,))]

    def _definer_views(self):
        return [r[0] for r in self.db.all(self.DEFINER_VIEWS, (self._chain(),))]

    def _privilege_violations(self):
        found = []
        targets = self._chain() + self._definer_views()
        for role in self._principals():
            for table in targets:
                for priv in ("DELETE", "TRUNCATE"):
                    if self.db.one("select has_table_privilege(%s, %s, %s)", (role, table, priv))[0]:
                        found.append(f"{role} holds {priv} on {table}")
        return found

    def _ownership_violations(self):
        found = [f"{table} is owned by {owner}" for table, owner in self.db.all(
            "select c.oid::regclass::text, pg_get_userbyid(c.relowner) from pg_class c"
            " where c.oid = any (%s::regclass[]) and pg_get_userbyid(c.relowner) <> %s order by 1",
            (self._chain(), self.EXPECTED_OWNER))]
        found += [f"{member} is a member of {self.EXPECTED_OWNER}" for (member,) in self.db.all(
            "select pg_get_userbyid(m.member) from pg_auth_members m join pg_roles r on r.oid = m.member"
            " where m.roleid = %s::regrole and not r.rolsuper order by 1", (self.EXPECTED_OWNER,))]
        return found

    def _rule_violations(self):
        return [f"rule {rule} on {table}" for table, rule in self.db.all(
            "select r.ev_class::regclass::text, r.rulename from pg_rewrite r"
            " join pg_class c on c.oid = r.ev_class join pg_namespace n on n.oid = c.relnamespace"
            " where " + self.USER_SCHEMAS + " and r.rulename <> '_RETURN' order by 1, 2")]

    def _deletes_chain(self, src):
        reachable = self._chain() + [r[0] for r in self.db.all(self.DEPENDENT_VIEWS, (self._chain(),))]
        # v7 (OpenAI review B2-1): relation names come from pg_class.relname, not from splitting
        # regclass text (a quoted name may contain dots), and each name matches both quoted
        # ("" escaped) and unquoted. The schema qualifier is any quoted or unquoted identifier
        # (v6, B1-1). Over-matching a same-named relation elsewhere only adds a false report.
        relnames = [r[0] for r in self.db.all(
            "select c.relname from pg_class c where c.oid = any (%s::regclass[])", (reachable,))]
        alternatives = []
        for name in relnames:
            alternatives.append('"' + re.escape(name.replace('"', '""')) + '"')
            alternatives.append(re.escape(name) + r'(?![\w$])')
        qualifier = r'(?:(?:"(?:[^"]|"")*"|[^\s".;()]+)\s*\.\s*)?'
        target = qualifier + "(?:" + "|".join(alternatives) + ")"
        return re.search(r"\bdelete\s+from\s+(?:only\s+)?" + target, src, re.I) or \
            re.search(r"\bmerge\s+into\s+(?:only\s+)?" + target, src, re.I) or \
            re.search(r"\btruncate\b[^;]*?\b" + target, src, re.I)

    def _function_violations(self):
        found = []
        for name, definition in self.db.all(self.FUNCTIONS):
            src = self._strip_comments(definition)
            if self._deletes_chain(src):
                found.append(f"{name} deletes or truncates along the cascade chain")
            if self.DYNAMIC.search(src):
                digest = self.db.one("select md5(%s)", (definition,))[0]
                if self.DYNAMIC_SQL_REVIEWED.get(name) != digest:
                    found.append(f"{name} uses unreviewed dynamic SQL")
        return found

    @contextlib.contextmanager
    def _mutation(self, *statements):
        self.db.reset()
        self.db.run("savepoint f10_mutation")
        try:
            for statement in statements:
                self.db.run(statement)
            yield
        finally:
            self.db.run("rollback to savepoint f10_mutation")
            self.db.run("release savepoint f10_mutation")

    # ---- the guarded properties ----------------------------------------------------
    def test_cascade_chain_is_the_documented_one(self):
        chain = self._chain()
        for table in ("handover_staff_actions", "handover_requests", "tenants"):
            self.assertIn(table, chain)

    def test_derived_roles_include_every_known_role(self):
        principals = self._principals()
        for role in self.KNOWN_ROLES:
            if self.db.one("select 1 from pg_roles where rolname = %s", (role,)) is not None:
                self.assertIn(role, principals)

    def test_no_application_or_platform_role_can_delete_or_truncate_along_the_chain(self):
        self.assertEqual(self._privilege_violations(), [])

    def test_chain_tables_have_the_pinned_owner_and_it_has_no_members(self):
        self.assertEqual(self._ownership_violations(), [])

    def test_no_rewrite_rules_outside_views(self):
        self.assertEqual(self._rule_violations(), [])

    def test_no_function_deletes_along_the_chain_or_runs_unreviewed_dynamic_sql(self):
        self.assertGreater(len(self.db.all(self.FUNCTIONS)), 0)
        self.assertEqual(self._function_violations(), [])

    def test_audit_table_trigger_set_is_exact(self):
        rows = self.db.all(
            "select tgname from pg_trigger where tgrelid = 'public.handover_staff_actions'::regclass"
            " and not tgisinternal order by 1")
        self.assertEqual([r[0] for r in rows], ["handover_staff_actions_actor", "handover_staff_actions_immutable",
                                                "handover_staff_actions_no_truncate"])

    # ---- negative fixtures: DELTA_3 K1-K4 and DELTA_4 R1-R6 -----------------------------
    def _assert_reported(self, violations, pattern):
        self.assertRegex("\n".join(violations), "(?m)^" + pattern + "$")

    def test_k1_delete_grant_to_a_known_role_is_caught(self):
        with self._mutation("grant delete on public.customers to app_backend"):
            self._assert_reported(self._privilege_violations(), r"app_backend holds DELETE on (public\.)?customers")

    def test_k2_delete_grant_to_a_new_role_is_caught(self):
        with self._mutation("create role f10_k2_probe nologin",
                            "grant delete on public.customers to f10_k2_probe"):
            self._assert_reported(self._privilege_violations(), r"f10_k2_probe holds DELETE on (public\.)?customers")

    def test_k3_hardened_definer_trigger_that_deletes_is_caught(self):
        with self._mutation(
                "create function app.f10_k3_probe() returns trigger language plpgsql security definer"
                " set search_path = '' as $$ begin delete from public.customers where false; return new; end $$",
                "revoke execute on function app.f10_k3_probe() from public",
                "create trigger f10_k3_probe after update on public.handover_requests"
                " for each row execute function app.f10_k3_probe()"):
            self._assert_reported(self._function_violations(),
                                  r"app\.f10_k3_probe\(\) deletes or truncates along the cascade chain")

    def test_k4_definer_with_dynamic_delete_is_caught(self):
        with self._mutation(
                "create function app.f10_k4_probe(t text) returns void language plpgsql security definer"
                " set search_path = '' as $$ begin execute pg_catalog.format('delete from public.%%I', t); end $$",
                "revoke execute on function app.f10_k4_probe(text) from public",
                "grant execute on function app.f10_k4_probe(text) to app_backend"):
            self._assert_reported(self._function_violations(), r"app\.f10_k4_probe\(text\) uses unreviewed dynamic SQL")

    def test_r1_sql_standard_body_definer_is_caught(self):
        with self._mutation(
                "create function app.f10_r1_probe(p uuid) returns void language sql security definer"
                " set search_path = pg_catalog, pg_temp begin atomic delete from public.customers where id = p; end",
                "revoke execute on function app.f10_r1_probe(uuid) from public"):
            self._assert_reported(self._function_violations(),
                                  r"app\.f10_r1_probe\(uuid\) deletes or truncates along the cascade chain")

    def test_r2_invoker_helper_called_by_a_definer_is_caught(self):
        with self._mutation(
                "create function app.f10_r2_helper(p uuid) returns void language plpgsql"
                " set search_path = pg_catalog, pg_temp as $$ begin delete from public.customers where id = p; end $$",
                "create function app.f10_r2_probe(p uuid) returns void language plpgsql security definer"
                " set search_path = pg_catalog, pg_temp as $$ begin perform app.f10_r2_helper(p); end $$"):
            self._assert_reported(self._function_violations(),
                                  r"app\.f10_r2_helper\(uuid\) deletes or truncates along the cascade chain")

    def test_r3_set_only_membership_in_the_owner_is_caught(self):
        with self._mutation("create role f10_r3_probe nologin",
                            f"grant {self.EXPECTED_OWNER} to f10_r3_probe with inherit false, set true"):
            self._assert_reported(self._ownership_violations(), f"f10_r3_probe is a member of {self.EXPECTED_OWNER}")

    def test_r4_rewrite_rule_is_caught(self):
        with self._mutation(
                "create rule f10_r4_probe as on update to public.handover_requests where false"
                " do also delete from public.customers where id = new.customer_id"):
            self._assert_reported(self._rule_violations(), r"rule f10_r4_probe on (public\.)?handover_requests")

    def test_r5_chain_table_owned_by_a_new_role_is_caught(self):
        with self._mutation("create role f10_r5_probe nologin",
                            "alter table public.conversations owner to f10_r5_probe"):
            self._assert_reported(self._ownership_violations(), r"(public\.)?conversations is owned by f10_r5_probe")

    def test_r6_comment_between_delete_and_from_is_caught(self):
        with self._mutation(
                "create function app.f10_r6_probe(p uuid) returns void language plpgsql security definer"
                " set search_path = pg_catalog, pg_temp as $$ begin delete/**/from public.customers where id = p; end $$"):
            self._assert_reported(self._function_violations(),
                                  r"app\.f10_r6_probe\(uuid\) deletes or truncates along the cascade chain")

    def test_b1_definer_rights_view_with_delete_grant_is_caught(self):
        with self._mutation("create view public.f10_b1_probe as select * from public.customers",
                            "grant delete on public.f10_b1_probe to app_backend"):
            self._assert_reported(self._privilege_violations(), r"app_backend holds DELETE on (public\.)?f10_b1_probe")

    def test_b1_nested_view_is_caught(self):
        with self._mutation(
                "create view public.f10_b1_inner with (security_invoker = true) as select * from public.customers",
                "create view public.f10_b1_outer as select * from public.f10_b1_inner",
                "grant delete on public.f10_b1_outer to app_backend"):
            self._assert_reported(self._privilege_violations(), r"app_backend holds DELETE on (public\.)?f10_b1_outer")

    def test_b2_merge_delete_in_a_definer_is_caught(self):
        with self._mutation(
                "create function app.f10_b2_probe(p uuid) returns void language plpgsql security definer"
                " set search_path = pg_catalog, pg_temp as $$ begin merge into public.customers c"
                " using (select p as id) s on c.id = s.id when matched then delete; end $$"):
            self._assert_reported(self._function_violations(),
                                  r"app\.f10_b2_probe\(uuid\) deletes or truncates along the cascade chain")

    def test_b5_definer_deleting_through_an_ungranted_view_is_caught(self):
        for invoker in (False, True):
            with self.subTest(security_invoker=invoker), self._mutation(
                    "create view public.f10_b5_view with (security_invoker = %s) as select * from public.customers"
                    % ("true" if invoker else "false"),
                    "create function app.f10_b5_probe(p uuid) returns void language plpgsql security definer"
                    " set search_path = pg_catalog, pg_temp as $$ begin delete from public.f10_b5_view where id = p; end $$"):
                self._assert_reported(self._function_violations(),
                                      r"app\.f10_b5_probe\(uuid\) deletes or truncates along the cascade chain")

    def test_b8_definer_deleting_through_a_view_in_another_schema_is_caught(self):
        # OpenAI review B1-1: the v5 scan accepted only an optional ``public.`` qualifier.
        for qualified in ("app.f10_b8_view", '"app"."f10_b8_view"', "app . f10_b8_view"):
            with self.subTest(target=qualified), self._mutation(
                    "create view app.f10_b8_view as select * from public.customers",
                    "create function app.f10_b8_probe(p uuid) returns void language plpgsql security definer"
                    " set search_path = pg_catalog, pg_temp as $$ begin delete from " + qualified +
                    " where id = p; end $$"):
                self._assert_reported(self._function_violations(),
                                      r"app\.f10_b8_probe\(uuid\) deletes or truncates along the cascade chain")

    def test_b9_quoted_identifiers_containing_dots_or_quotes_are_caught(self):
        # OpenAI review B2-1: v6 split regclass text on '.' and so missed quoted names with dots.
        for label, ddl, target in (
                ("dotted_schema", ['create schema "f10.sch"',
                                   'create view "f10.sch".f10_b9_view as select * from public.customers'],
                 '"f10.sch".f10_b9_view'),
                ("dotted_view", ['create view app."f10.b9_view" as select * from public.customers'],
                 'app."f10.b9_view"'),
                ("quote_in_view", ['create view app."f10""b9" as select * from public.customers'],
                 'app."f10""b9"')):
            with self.subTest(case=label), self._mutation(
                    *ddl,
                    "create function app.f10_b9_probe(p uuid) returns void language plpgsql security definer"
                    " set search_path = pg_catalog, pg_temp as $$ begin delete from " + target +
                    " where id = p; end $$"):
                self._assert_reported(self._function_violations(),
                                      r"app\.f10_b9_probe\(uuid\) deletes or truncates along the cascade chain")

    def test_b4_security_invoker_view_is_not_a_violation(self):
        # control: an invoker view needs the caller's own DELETE on the base table, so it is safe
        with self._mutation(
                "create view public.f10_b4_probe with (security_invoker = true) as select * from public.customers",
                "grant delete on public.f10_b4_probe to app_backend"):
            self.assertFalse([v for v in self._definer_views() if v.endswith("f10_b4_probe")])
            self.assertEqual(self._privilege_violations(), [])

    def test_negative_fixtures_leave_no_trace(self):
        self.assertIsNone(self.db.one("select 1 from pg_roles where rolname ~ '^f10_'"))
        self.assertIsNone(self.db.one("select 1 from pg_proc where proname ~ '^f10_'"))
        self.assertIsNone(self.db.one("select 1 from pg_rewrite where rulename ~ '^f10_'"))
        self.assertIsNone(self.db.one("select 1 from pg_class where relname ~ '^f10_'"))
        self.assertEqual(self.db.one("select pg_get_userbyid(relowner) from pg_class"
                                     " where oid = 'public.conversations'::regclass")[0], self.EXPECTED_OWNER)


class EpaGuardsFireTests(_DbTest):
    def test_0046_guards_fire_for_app_backend(self):
        # whatsapp_webhook_events lease guard (0046), fired by an app_backend UPDATE
        ev = self.db.one(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key, status)"
            " select %s, id, %s, '254700000000', 'processing' from public.tenant_channels where tenant_id = %s limit 1"
            " returning id", (TENANT_ONE_ID, "wamid.in." + uuid.uuid4().hex, TENANT_ONE_ID))
        self.assertIsNotNone(ev, "seed channel for tenant one is required")
        if ev:
            self.db.as_backend(TENANT_ONE_ID)
            self.assertFails(self.db.fails(
                "update public.whatsapp_webhook_events set lease_generation = 5 where id = %s", (ev[0],)), "23514")

    def test_0047_guards_fire_for_app_backend(self):
        hid = self.db.handover(status="failed")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails("update public.handover_requests set status = 'pending' where id = %s", (hid,)), "23514")


# =====================================================================================
# W2 / AT-15: concurrent claims (committed rows, two app_backend connections)
# =====================================================================================
class ConcurrencyTests(SaasDatabaseTestCase):
    def _committed_row(self):
        with contextlib.closing(_connect()) as conn:
            hid = conn.execute(
                "insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key, dedupe_key,"
                " reason, notify_by_worker) values (%s, %s, 'Cake', %s, %s, 'unlisted_product', true) returning id",
                (TENANT_ONE_ID, "2547" + uuid.uuid4().hex[:8], uuid.uuid4().hex, uuid.uuid4().hex)).fetchone()[0]
            conn.commit()
        self.addCleanup(self._drop, hid)
        return hid

    @staticmethod
    def _drop(hid):
        with contextlib.closing(_connect()) as conn:
            conn.execute("delete from public.handover_requests where id = %s", (hid,))
            conn.commit()

    def _backend(self):
        url = app_backend_test_url()
        conn = _connect(url)
        conn.execute("select set_config('app.tenant_id', %s, false)", (TENANT_ONE_ID,))
        conn.commit()
        return conn

    CLAIM = ("update public.handover_requests set status = 'notifying', notify_claim_token = %s,"
             " notify_claim_generation = notify_claim_generation + 1,"
             " notify_claim_expires_at = clock_timestamp() + interval '60 seconds'"
             " where id = %s and status = 'pending' and notify_by_worker and notify_claim_token is null")

    def test_w2_exactly_one_concurrent_claim_wins(self):
        hid = self._committed_row()
        a, b = self._backend(), self._backend()
        try:
            a.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            first = a.execute(self.CLAIM, (str(uuid.uuid4()), hid)).rowcount
            result = {}

            def contender():
                b.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
                result["n"] = b.execute(self.CLAIM, (str(uuid.uuid4()), hid)).rowcount
                b.commit()

            thread = threading.Thread(target=contender)
            thread.start()
            thread.join(0.5)
            self.assertTrue(thread.is_alive(), "the contender must wait on the row lock")
            a.commit()
            thread.join(10)
            self.assertEqual((first, result.get("n")), (1, 0))
        finally:
            a.close()
            b.close()
        with contextlib.closing(_connect()) as conn:
            self.assertEqual(conn.execute(
                "select status, notify_claim_generation from public.handover_requests where id = %s", (hid,)).fetchone(),
                ("notifying", 1))

    # ---- OpenAI review B1-4: genuine races between a late outcome and expiry recovery ---------
    RECOVERY = ("update public.handover_requests set status = 'uncertain', notify_claim_token = null,"
                " notify_claim_expires_at = null where id = %s and status = 'notifying'"
                " and notify_claim_expires_at <= clock_timestamp()")
    OUTCOME = ("update public.handover_requests set status = 'notified', notified_at = now(),"
               " notify_outcome_token = %s, notify_claim_token = null, notify_claim_expires_at = null"
               " where id = %s and notify_claim_token = %s")

    def _expired_claim(self, hid):
        a = self._backend()
        a.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
        token = str(uuid.uuid4())
        short = self.CLAIM.replace("interval '60 seconds'", "interval '300 milliseconds'")
        self.assertEqual(a.execute(short, (token, hid)).rowcount, 1)
        a.commit()
        a.close()
        time.sleep(0.5)
        return token

    def _race(self, first_sql, first_args, second_sql, second_args):
        """Connection 1 runs first_sql and holds the row lock; connection 2 runs second_sql, must
        block on that lock, and is re-evaluated against the committed row. Returns both rowcounts."""
        one, two = self._backend(), self._backend()
        try:
            one.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            first = one.execute(first_sql, first_args).rowcount
            result = {}

            def contender():
                try:
                    two.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
                    result["n"] = two.execute(second_sql, second_args).rowcount
                    two.commit()
                except Exception as exc:  # noqa: BLE001 -- reported to the test thread
                    result["error"] = exc
                    two.rollback()

            thread = threading.Thread(target=contender)
            thread.start()
            # OpenAI review B2-3: observe the lock wait itself instead of inferring it from timing.
            pid = two.info.backend_pid
            waiting = False
            with contextlib.closing(_connect()) as observer:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not waiting:
                    waiting = observer.execute(
                        "select wait_event_type = 'Lock' from pg_stat_activity where pid = %s",
                        (pid,)).fetchone() == (True,)
                    observer.rollback()
                    if not waiting:
                        time.sleep(0.05)
            self.assertTrue(waiting, "the second writer must be waiting on a lock")
            self.assertTrue(thread.is_alive())
            one.commit()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            return first, result
        finally:
            one.close()
            two.close()

    def test_at15b_outcome_blocked_behind_recovery_is_fenced(self):
        hid = self._committed_row()
        stale = self._expired_claim(hid)
        first, result = self._race(self.RECOVERY, (hid,), self.OUTCOME, (stale, hid, stale))
        self.assertEqual(first, 1)
        self.assertEqual(result, {"n": 0})     # re-evaluated: the claim token is gone
        with contextlib.closing(_connect()) as conn:
            self.assertEqual(conn.execute(
                "select status, notify_claim_token, notify_outcome_token::text from public.handover_requests"
                " where id = %s", (hid,)).fetchone(), ("uncertain", None, stale))

    def test_at15c_recovery_blocked_behind_the_outcome_does_nothing(self):
        hid = self._committed_row()
        token = self._expired_claim(hid)        # an expired holder may still report until recovered (F2)
        first, result = self._race(self.OUTCOME, (token, hid, token), self.RECOVERY, (hid,))
        self.assertEqual(first, 1)
        self.assertEqual(result, {"n": 0})     # re-evaluated: no longer notifying
        with contextlib.closing(_connect()) as conn:
            self.assertEqual(conn.execute(
                "select status, notify_outcome_token::text from public.handover_requests where id = %s",
                (hid,)).fetchone(), ("notified", token))

    def test_at15_stale_claimant_after_restart_is_fenced(self):
        hid = self._committed_row()
        a = self._backend()
        try:
            a.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            stale = str(uuid.uuid4())
            short = self.CLAIM.replace("interval '60 seconds'", "interval '300 milliseconds'")
            self.assertEqual(a.execute(short, (stale, hid)).rowcount, 1)
            a.commit()
            time.sleep(0.5)          # the worker "restarts"; its claim expires
            # E5 recovery by another process: no token, only after expiry, only to uncertain
            a.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            self.assertEqual(a.execute(
                "update public.handover_requests set status = 'uncertain', notify_claim_token = null,"
                " notify_claim_expires_at = null where id = %s and status = 'notifying'"
                " and notify_claim_expires_at <= clock_timestamp()", (hid,)).rowcount, 1)
            a.commit()
            a.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            with self.assertRaises(errors.CheckViolation):
                a.execute("update public.handover_requests set status = 'notified', notified_at = now(),"
                          " notify_outcome_token = %s, notify_claim_token = null, notify_claim_expires_at = null"
                          " where id = %s", (stale, hid))
            a.rollback()
        finally:
            a.close()


if __name__ == "__main__":
    unittest.main()
