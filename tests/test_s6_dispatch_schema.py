"""Phase 1, S6 Stage 1: migration 0046 (inbound recovery, shared FIFO, reconciliation).

Proves the accepted design (S6_DESIGN_SPECIFICATION_v8 with v3-v7) at the database level:

* registry properties P1-P8 (bidirectional 4-column deferred foreign keys);
* state, policy and stage domains; claim/token pairing; intent creation guard;
* transition guards (automatic transitions, audited-only exits from uncertain, media and
  provider-id promotion, upload abandonment);
* reconciliation audit: reason/stage/state/evidence bindings, immutability, TRUNCATE,
  database-enforced actor (verified subject, tenant context, active membership, owner-only
  abandonment);
* app.active_member_role tests H1-H14 and app.active_dispatch_tenants;
* tenant-safe channel references, inbound lease guards, legacy compatibility;
* structure: RLS forced, exact grants, no exposed-role access.

Every test runs in one transaction that is rolled back. Deferred foreign keys are checked
with ``SET CONSTRAINTS ALL IMMEDIATE`` inside a savepoint, which evaluates exactly the
checks COMMIT would, without committing.
"""

from __future__ import annotations

import contextlib
import json
import re
import unittest
import uuid
from pathlib import Path

from psycopg import errors

try:
    from .saas_test_support import (
        AUTHENTICATED_INACCESSIBLE_TABLES,
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_ONE_STAFF_USER_ID,
        TENANT_SCOPED_TABLES,
        TENANT_TWO_CHANNEL_ID,
        TENANT_TWO_ID,
        TENANT_TWO_OWNER_USER_ID,
        SaasDatabaseTestCase,
        _connect,
    )
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        AUTHENTICATED_INACCESSIBLE_TABLES,
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_ONE_STAFF_USER_ID,
        TENANT_SCOPED_TABLES,
        TENANT_TWO_CHANNEL_ID,
        TENANT_TWO_ID,
        TENANT_TWO_OWNER_USER_ID,
        SaasDatabaseTestCase,
        _connect,
    )

MIGRATION = (
    Path(__file__).resolve().parents[1] / "db" / "migrations" / "0046_dispatch_fifo_and_recovery.sql"
)
NEW_TABLES = ("conversation_dispatch", "dispatch_allocations", "dispatch_reconciliation_events")
CHANNELS = {TENANT_ONE_ID: TENANT_ONE_CHANNEL_ID, TENANT_TWO_ID: TENANT_TWO_CHANNEL_ID}


def _code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


# =====================================================================================
# Static checks on the migration file
# =====================================================================================
class Migration0046FileTests(unittest.TestCase):
    def test_new_tables_have_forced_rls_and_exact_grants(self):
        code = _code(MIGRATION)
        for table in NEW_TABLES:
            self.assertRegex(code, rf"alter table public\.{table} enable row level security;")
            self.assertRegex(code, rf"alter table public\.{table} force row level security;")
        self.assertRegex(code, r"grant select, insert, update on public\.conversation_dispatch to app_backend;")
        self.assertRegex(code, r"grant select, insert on public\.dispatch_allocations to app_backend;")
        self.assertRegex(code, r"grant select, insert on public\.dispatch_reconciliation_events to app_backend;")

    def test_no_grant_to_exposed_or_platform_roles(self):
        code = _code(MIGRATION)
        self.assertNotRegex(code, r"\bgrant\b[^;]*\bto\b[^;]*\b(anon|authenticated|service_role|saas_platform_admin)\b")
        # The provisioner receives only the temporary CREATE needed to own the definers.
        grants_to_provisioner = re.findall(r"grant ([^;]*) to saas_platform_provisioner;", code)
        self.assertEqual(grants_to_provisioner, ["create on schema app"])
        self.assertRegex(code, r"revoke create on schema app from saas_platform_provisioner;")

    def test_additive_only(self):
        code = _code(MIGRATION).lower()
        for forbidden in ("drop table", "drop column", "truncate public", "delete from", "update public."):
            self.assertNotIn(forbidden, code)
        # The only dropped constraint is the webhook status check, re-added NOT VALID.
        self.assertEqual(
            re.findall(r"drop constraint (\w+)", code), ["whatsapp_webhook_events_status_check"]
        )

    def test_no_cascade_on_the_reconciliation_audit(self):
        code = _code(MIGRATION)
        block = code[code.index("create table public.dispatch_reconciliation_events"):]
        block = block[: block.index(");\n")]
        self.assertNotIn("cascade", block.lower())

    def test_legacy_incompatible_fks_are_not_valid(self):
        code = _code(MIGRATION)
        for name in ("quotation_deliveries_channel_tenant_fkey", "quotation_deliveries_conversation_channel_fkey"):
            self.assertRegex(code, rf"add constraint {name}[^;]*not valid", name)

    def test_delivery_history_fks_never_cascade(self):
        # F46-4: removing a conversation or channel must never delete quotation delivery history.
        code = _code(MIGRATION)
        for name in ("quotation_deliveries_channel_tenant_fkey", "quotation_deliveries_conversation_channel_fkey"):
            block = code[code.index(f"add constraint {name}"):]
            block = block[: block.index("not valid")]
            self.assertIn("on delete no action", block, name)
            self.assertNotIn("cascade", block, name)

    def test_backend_delete_on_operational_tables_is_revoked(self):
        # F46-2 (Stages 1 and 2): an intent leaves the queue only through audited transitions,
        # never by DELETE of the intent, its conversation or its customer.
        self.assertRegex(
            _code(MIGRATION),
            r"revoke delete on public\.messages, public\.quotation_deliveries, public\.conversations,"
            r"\s+public\.customers from app_backend;",
        )

    def test_the_revoke_is_verified_fail_closed(self):
        code = _code(MIGRATION)
        self.assertIn("has_table_privilege('app_backend', t, 'DELETE')", code)
        for table in ("messages", "quotation_deliveries", "conversations", "customers"):
            self.assertIn(f"'public.{table}'", code)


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

    # ---- statements -------------------------------------------------------------
    def one(self, sql, params=()):
        self.cur.execute(sql, params)
        return self.cur.fetchone()

    def run(self, sql, params=()):
        self.cur.execute(sql, params)

    @contextlib.contextmanager
    def savepoint(self):
        self._sp += 1
        name = f"sp{self._sp}"
        self.cur.execute(f"savepoint {name}")
        try:
            yield
        except Exception:
            self.cur.execute(f"rollback to savepoint {name}")
            raise
        else:
            self.cur.execute(f"rollback to savepoint {name}")

    def fails(self, sql, params=(), *, immediate=False):
        """Run ``sql`` in a savepoint; return the database error (None if it succeeded)."""
        self._sp += 1
        name = f"sp{self._sp}"
        self.cur.execute(f"savepoint {name}")
        try:
            if callable(sql):
                sql()
            else:
                self.cur.execute(sql, params)
            if immediate:
                self.cur.execute("set constraints all immediate")
        except errors.Error as error:
            self.cur.execute(f"rollback to savepoint {name}")
            return error
        self.cur.execute(f"rollback to savepoint {name}")
        return None

    def commits(self, fn) -> errors.Error | None:
        """Run ``fn`` then the commit-time (deferred) checks, in a savepoint."""
        return self.fails(fn, immediate=True)

    # ---- context ----------------------------------------------------------------
    def as_backend(self, tenant_id, user_id=None):
        self.run("set local role app_backend")
        self.run("select set_config('app.tenant_id', %s, true)", (str(tenant_id) if tenant_id else "",))
        claims = json.dumps({"sub": str(user_id)}) if user_id else ""
        self.run("select set_config('request.jwt.claims', %s, true)", (claims,))

    def reset(self):
        self.run("reset role")
        self.run("select set_config('app.tenant_id', '', true)")
        self.run("select set_config('request.jwt.claims', '', true)")

    # ---- rows -------------------------------------------------------------------
    def conversation(self, tenant_id=TENANT_ONE_ID):
        wa_id = "2547" + uuid.uuid4().hex[:8]
        customer = self.one(
            "insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
            (tenant_id, wa_id),
        )[0]
        conv = self.one(
            "insert into public.conversations (tenant_id, customer_id, channel_id) "
            "values (%s, %s, %s) returning id",
            (tenant_id, customer, CHANNELS[tenant_id]),
        )[0]
        return str(conv)

    def event(self, tenant_id=TENANT_ONE_ID, status="processing"):
        # A legacy (token-less) event as the live release writes it: inserted processing (0048 rule
        # I1), then moved to its final status by the old update path (rule U5).
        event = str(self.one(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key) "
            "values (%s, %s, %s, '254700000000') returning id",
            (tenant_id, CHANNELS[tenant_id], "wamid.in." + uuid.uuid4().hex),
        )[0])
        if status != "processing":
            self.run("update public.whatsapp_webhook_events set status = %s where id = %s", (status, event))
        return event

    def leased_event(self, tenant_id=TENANT_ONE_ID):
        """A new-path event holding a valid lease: accepted born expired (0048 I2), then claimed (U2)."""
        event = str(self.one(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key,"
            " lease_token, lease_generation, lease_expires_at)"
            " values (%s, %s, %s, '254700000000', gen_random_uuid(), 1, clock_timestamp()) returning id",
            (tenant_id, CHANNELS[tenant_id], "wamid.in." + uuid.uuid4().hex),
        )[0])
        self.run(
            "update public.whatsapp_webhook_events set lease_token = gen_random_uuid(),"
            " lease_generation = lease_generation + 1, processing_attempts = processing_attempts + 1,"
            " lease_expires_at = clock_timestamp() + interval '30 seconds' where id = %s", (event,))
        return event

    def next_seq(self, conv, tenant_id=TENANT_ONE_ID):
        return self.one(
            "insert into public.conversation_dispatch (tenant_id, conversation_id, next_dispatch_seq) "
            "values (%s, %s, 1) on conflict (tenant_id, conversation_id) do update "
            "set next_dispatch_seq = conversation_dispatch.next_dispatch_seq + 1 returning next_dispatch_seq",
            (tenant_id, conv),
        )[0]

    def message(self, conv, *, tenant_id=TENANT_ONE_ID, seq="auto", state="pending",
                policy="ai_active_only", event=None, register=True, message_type="text"):
        if seq == "auto":
            seq = self.next_seq(conv, tenant_id)
        mid = str(self.one(
            "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
            " message_type, body_text, dispatch_seq, dispatch_state, send_policy, source_event_id)"
            " values (%s, %s, %s, 'outbound', 'assistant', %s, 'hello', %s, %s, %s, %s) returning id",
            (tenant_id, CHANNELS[tenant_id], conv, message_type, seq, state if seq is not None else None,
             policy if seq is not None else None, event),
        )[0])
        if register and seq is not None:
            self.register("message", tenant_id, conv, seq, mid)
        return mid, seq

    def legacy_message(self, conv, tenant_id=TENANT_ONE_ID, direction="outbound"):
        return str(self.one(
            "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, body_text)"
            " values (%s, %s, %s, %s, %s, 'legacy') returning id",
            (tenant_id, CHANNELS[tenant_id], conv, direction,
             "assistant" if direction == "outbound" else "customer"),
        )[0])

    def quotation(self, tenant_id=TENANT_ONE_ID):
        return str(self.one(
            "insert into public.quotations (tenant_id, quotation_number, customer_name, issue_date, expiry_date,"
            " currency, subtotal, total, tax_treatment)"
            " values (%s, %s, 'Test Customer', current_date, current_date + 7, 'KES', 100, 100, 'none')"
            " returning id",
            (tenant_id, "Q-" + uuid.uuid4().hex[:8]),
        )[0])

    def delivery(self, conv, *, tenant_id=TENANT_ONE_ID, seq="auto", event=None, register=True,
                 channel_id="same", policy="ai_active_only"):
        if seq == "auto":
            seq = self.next_seq(conv, tenant_id)
        quotation = self.quotation(tenant_id)
        channel = CHANNELS[tenant_id] if channel_id == "same" else channel_id
        did = str(self.one(
            "insert into public.quotation_deliveries (tenant_id, quotation_id, channel_id, conversation_id,"
            " customer_wa_id, idempotency_key, dispatch_seq, dispatch_state, send_policy, sender_type,"
            " source_event_id)"
            " values (%s, %s, %s, %s, '254700000000', %s, %s, %s, %s, %s, %s) returning id",
            (tenant_id, quotation, channel, conv, uuid.uuid4().hex, seq,
             "pending" if seq is not None else None, policy if seq is not None else None,
             "assistant" if seq is not None else None, event),
        )[0])
        if register and seq is not None:
            self.register("quotation_delivery", tenant_id, conv, seq, did)
        return did, seq

    def register(self, kind, tenant_id, conv, seq, source_id):
        column = "message_id" if kind == "message" else "quotation_delivery_id"
        self.run(
            f"insert into public.dispatch_allocations (tenant_id, conversation_id, dispatch_seq, source_kind, {column})"
            " values (%s, %s, %s, %s, %s)",
            (tenant_id, conv, seq, kind, source_id),
        )

    def member(self, tenant_id, role="owner", status="active"):
        user = str(uuid.uuid4())
        self.run(
            "insert into public.tenant_users (tenant_id, user_id, role, status) values (%s, %s, %s, %s)",
            (tenant_id, user, role, status),
        )
        return user


def _code_of(error):
    return getattr(error, "sqlstate", None)


class _DbTest(SaasDatabaseTestCase):
    def setUp(self):
        self.db = _Db()
        self.conv = self.db.conversation()

    def tearDown(self):
        self.db.close()

    def assertFails(self, error, sqlstate=None, contains=None):
        self.assertIsNotNone(error, "statement unexpectedly succeeded")
        if sqlstate:
            self.assertEqual(_code_of(error), sqlstate, str(error))
        if contains:
            self.assertIn(contains, str(error))

    def assertSucceeds(self, error):
        self.assertIsNone(error, str(error))


# =====================================================================================
# Structure
# =====================================================================================
class StructureTests(_DbTest):
    def test_new_tables_have_rls_enabled_and_forced(self):
        for table in NEW_TABLES:
            row = self.db.one(
                "select relrowsecurity, relforcerowsecurity from pg_class where oid = %s::regclass",
                (f"public.{table}",),
            )
            self.assertEqual(row, (True, True), table)

    def test_exact_table_privileges(self):
        expected = {
            "conversation_dispatch": {"SELECT", "INSERT", "UPDATE"},
            "dispatch_allocations": {"SELECT", "INSERT"},
            "dispatch_reconciliation_events": {"SELECT", "INSERT"},
        }
        privileges = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
        for table, granted in expected.items():
            for role in ("app_backend", "anon", "authenticated", "saas_platform_admin", "public"):
                if role != "public" and not self.db.one("select exists (select 1 from pg_roles where rolname = %s)", (role,))[0]:
                    continue
                for privilege in privileges:
                    if role == "public":
                        has = self.db.one(
                            "select exists (select 1 from aclexplode((select relacl from pg_class where oid = %s::regclass))"
                            " where grantee = 0 and privilege_type = %s)",
                            (f"public.{table}", privilege),
                        )[0]
                    else:
                        has = self.db.one(
                            "select has_table_privilege(%s, %s, %s)", (role, f"public.{table}", privilege)
                        )[0]
                    want = role == "app_backend" and privilege in granted
                    self.assertEqual(has, want, f"{role} {privilege} on {table}")

    def test_registries_name_the_new_tables(self):
        scoped = {name for name, _ in TENANT_SCOPED_TABLES}
        for table in NEW_TABLES:
            self.assertIn(table, scoped)
            self.assertIn(table, AUTHENTICATED_INACCESSIBLE_TABLES)

    def test_definers_are_provisioner_owned_pinned_and_backend_only(self):
        for signature in ("app.active_member_role(uuid)", "app.active_dispatch_tenants()"):
            owner, secdef, config = self.db.one(
                "select pg_get_userbyid(proowner), prosecdef, proconfig from pg_proc"
                " where oid = to_regprocedure(%s)", (signature,),
            )
            self.assertEqual(owner, "saas_platform_provisioner", signature)
            self.assertTrue(secdef, signature)
            self.assertEqual(config, ["search_path=pg_catalog, pg_temp"], signature)
            for role in ("anon", "authenticated", "saas_platform_admin", "service_role"):
                if self.db.one("select exists (select 1 from pg_roles where rolname = %s)", (role,))[0]:
                    self.assertFalse(
                        self.db.one("select has_function_privilege(%s, %s, 'EXECUTE')", (role, signature))[0],
                        f"{role} can execute {signature}",
                    )
            self.assertTrue(
                self.db.one("select has_function_privilege('app_backend', %s, 'EXECUTE')", (signature,))[0]
            )
            public_execute = self.db.one(
                "select exists (select 1 from aclexplode((select proacl from pg_proc where oid = to_regprocedure(%s)))"
                " where grantee = 0)", (signature,),
            )[0]
            self.assertFalse(public_execute, signature)

    def test_provisioner_has_no_lingering_create_on_app(self):
        self.assertFalse(self.db.one("select has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE')")[0])

    def test_active_dispatch_tenants_lists_only_active_tenants(self):
        self.db.as_backend(None)
        listed = {str(r[0]) for r in (self.db.cur.execute("select * from app.active_dispatch_tenants()") or self.db.cur).fetchall()}
        self.db.reset()
        active = {str(r[0]) for r in (self.db.cur.execute("select id from public.tenants where status = 'active'") or self.db.cur).fetchall()}
        self.assertEqual(listed, active)


# =====================================================================================
# Registry properties P1-P8 (design v3 section 1.3)
# =====================================================================================
class RegistryPropertyTests(_DbTest):
    """P1-P8 are proved at the level of the 0046 foreign keys and unique constraints.

    Since 0050, the H2 counter guards refuse most of these scenarios EARLIER (23514,
    'dispatch_allocation:'). Each property is therefore proved twice, never weakened (plan
    F50-04): with the 0050 guards in place (the guard's refusal), and with the 0050 H2 triggers
    disabled inside this test's own rolled-back transaction (the original 0046 FK/unique-level
    refusal, exactly as before 0050).
    """

    _H2_TRIGGERS = (("public.dispatch_allocations", "dispatch_allocations_counter_guard"),
                    ("public.conversation_dispatch", "conversation_dispatch_step_guard"),
                    ("public.conversation_dispatch", "conversation_dispatch_consumed_at_commit"))

    @contextlib.contextmanager
    def without_0050_h2(self):
        for table, trigger in self._H2_TRIGGERS:
            self.db.run(f"alter table {table} disable trigger {trigger}")
        try:
            yield
        finally:
            for table, trigger in self._H2_TRIGGERS:
                self.db.run(f"alter table {table} enable trigger {trigger}")

    def assertRefusedBothWays(self, scenario, code_0046, h2_contains):
        self.assertFails(self.db.commits(scenario), "23514", h2_contains)
        with self.without_0050_h2():
            self.assertFails(self.db.commits(scenario), code_0046)

    def test_p1_sequenced_source_without_registry_entry_cannot_commit(self):
        for make in (lambda: self.db.message(self.conv, register=False),
                     lambda: self.db.delivery(self.conv, register=False)):
            self.assertRefusedBothWays(make, "23503", "dispatch_allocation: H2.4")

    def test_p1_success_path(self):
        self.assertSucceeds(self.db.commits(lambda: (self.db.message(self.conv), self.db.delivery(self.conv))))

    def test_p2_registry_cannot_point_at_null_sequence_source(self):
        def scenario():
            mid = self.db.legacy_message(self.conv)
            self.db.register("message", TENANT_ONE_ID, self.conv, 1, mid)
        self.assertRefusedBothWays(scenario, "23503", "dispatch_allocation: H2.2")

    def test_p3_registry_cannot_point_at_a_different_sequence(self):
        def scenario():
            mid, seq = self.db.message(self.conv, register=False)
            self.db.register("message", TENANT_ONE_ID, self.conv, seq + 5, mid)
        self.assertRefusedBothWays(scenario, "23503", "dispatch_allocation: H2.2")

    def test_p4_registry_cannot_point_at_another_conversation_or_tenant(self):
        other_conv = self.db.conversation()
        other_tenant_conv = self.db.conversation(TENANT_TWO_ID)

        def other_conversation():
            mid, seq = self.db.message(self.conv, register=False)
            self.db.register("message", TENANT_ONE_ID, other_conv, seq, mid)
        self.assertRefusedBothWays(other_conversation, "23503", "dispatch_allocation: H2.2")

        def other_tenant():
            mid, seq = self.db.message(self.conv, register=False)
            self.db.register("message", TENANT_TWO_ID, other_tenant_conv, seq, mid)
        self.assertRefusedBothWays(other_tenant, "23503", "dispatch_allocation: H2.2")

    def test_p5_duplicate_sequence_across_tables_cannot_commit(self):
        # Unchanged by 0050: the second registry row carries the counter value, so H2.2 passes it
        # and the registry primary key refuses it.
        def scenario():
            _, seq = self.db.message(self.conv)
            self.db.delivery(self.conv, seq=seq)
        self.assertFails(self.db.commits(scenario), "23505")

    def test_p6_source_cannot_have_two_registry_entries(self):
        def scenario():
            mid, seq = self.db.message(self.conv)
            self.db.register("message", TENANT_ONE_ID, self.conv, seq + 1, mid)
        self.assertRefusedBothWays(scenario, "23505", "dispatch_allocation: H2.2")

    def test_p7_legacy_null_sequence_rows_need_no_registry_entry(self):
        def scenario():
            self.db.legacy_message(self.conv)
            self.db.legacy_message(self.conv, direction="inbound")
            self.db.delivery(self.conv, seq=None)
        self.assertSucceeds(self.db.commits(scenario))

    def test_p8_rollback_removes_counter_intent_and_registry_together(self):
        before = self.db.one(
            "select count(*) from public.conversation_dispatch where conversation_id = %s", (self.conv,)
        )[0]
        with contextlib.suppress(RuntimeError):
            with self.db.savepoint():
                mid, _ = self.db.message(self.conv)
                raise RuntimeError("abort the business transaction")
        self.assertEqual(
            self.db.one("select count(*) from public.conversation_dispatch where conversation_id = %s", (self.conv,))[0],
            before,
        )
        self.assertEqual(self.db.one("select count(*) from public.messages where id = %s", (mid,))[0], 0)
        self.assertEqual(
            self.db.one("select count(*) from public.dispatch_allocations where message_id = %s", (mid,))[0], 0
        )

    def test_registered_sequence_is_immutable(self):
        def scenario():
            mid, seq = self.db.message(self.conv)
            self.db.run("set constraints all immediate")
            self.db.run("update public.messages set dispatch_seq = dispatch_seq + 1 where id = %s", (mid,))
        self.assertFails(self.db.fails(scenario), "23514")

    def test_deleting_a_conversation_without_deliveries_cascades_messages_and_registry(self):
        def scenario():
            self.db.message(self.conv)
            self.db.run("set constraints all immediate")
            self.db.run("delete from public.conversations where id = %s", (self.conv,))
            remaining = self.db.one(
                "select count(*) from public.dispatch_allocations where conversation_id = %s", (self.conv,)
            )[0]
            assert remaining == 0, remaining
        self.assertSucceeds(self.db.commits(scenario))

    def test_a_conversation_with_quotation_deliveries_cannot_be_deleted(self):
        # F46-4: delivery history is preserved; the delete is refused and nothing is removed.
        def scenario():
            self.db.message(self.conv)
            self.db.delivery(self.conv)
            self.db.run("set constraints all immediate")
            self.db.run("delete from public.conversations where id = %s", (self.conv,))
        error = self.db.fails(scenario, immediate=True)
        self.assertFails(error, "23503")
        self.assertEqual(error.diag.constraint_name, "quotation_deliveries_conversation_channel_fkey")


# =====================================================================================
# Finalisation Stage 1: F46-2 (no DELETE of outbound intents) and F46-4 (history preserved)
# =====================================================================================
class OutboundDeleteAndHistoryTests(_DbTest):
    PROTECTED = ("public.messages", "public.quotation_deliveries", "public.conversations", "public.customers")

    def test_backend_holds_no_delete_on_outbound_intent_tables(self):
        for table in self.PROTECTED:
            with self.subTest(table=table):
                held = {
                    p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                    if self.db.one("select has_table_privilege('app_backend', %s, %s)", (table, p))[0]
                }
                self.assertEqual(held, {"SELECT", "INSERT", "UPDATE"})

    def test_backend_cannot_delete_a_message_intent_or_a_legacy_message(self):
        mid, _ = self.db.message(self.conv)
        legacy = self.db.legacy_message(self.conv)
        self.db.as_backend(TENANT_ONE_ID)
        for row in (mid, legacy):
            with self.subTest(row=row):
                self.assertFails(self.db.fails("delete from public.messages where id = %s", (row,)), "42501")

    def test_backend_cannot_delete_a_delivery_intent_or_a_legacy_delivery(self):
        did, _ = self.db.delivery(self.conv)
        legacy, _ = self.db.delivery(self.conv, seq=None)
        self.db.as_backend(TENANT_ONE_ID)
        for row in (did, legacy):
            with self.subTest(row=row):
                self.assertFails(
                    self.db.fails("delete from public.quotation_deliveries where id = %s", (row,)), "42501"
                )

    def test_backend_state_transitions_still_work(self):
        # 0051 (C-6): pending -> suppressed now needs a reason; the J3 one is used here.
        mid, _ = self.db.message(self.conv)
        self.db.run("update public.conversations set ai_mode = 'human' where id = %s", (self.conv,))
        self.db.run("set constraints all immediate")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertSucceeds(self.db.fails(
            "update public.messages set dispatch_state = 'suppressed', suppression_reason = 'mode_ineligible'"
            " where id = %s", (mid,)))

    def test_backend_cannot_delete_a_conversation_or_a_customer(self):
        customer = self.db.one("select customer_id from public.conversations where id = %s", (self.conv,))[0]
        self.db.message(self.conv)
        self.db.as_backend(TENANT_ONE_ID)
        for sql, key in (("delete from public.conversations where id = %s", self.conv),
                         ("delete from public.customers where id = %s", customer)):
            with self.subTest(sql=sql):
                self.assertFails(self.db.fails(sql, (key,)), "42501")
        self.db.reset()
        self.assertEqual(self.db.one(
            "select count(*) from public.messages where conversation_id = %s", (self.conv,))[0], 1)

    def test_backend_cannot_delete_a_tenant(self):
        self.db.as_backend(TENANT_ONE_ID)
        self.assertFails(self.db.fails("delete from public.tenants where id = %s", (TENANT_ONE_ID,)), "42501")

    def test_backend_normal_customer_and_conversation_writes_still_work(self):
        self.db.as_backend(TENANT_ONE_ID)
        wa_id = "2547" + uuid.uuid4().hex[:8]
        self.assertSucceeds(self.db.fails(
            "insert into public.customers (tenant_id, wa_id, name) values (app.current_tenant_id(), %s, 'A')"
            " on conflict (tenant_id, wa_id) do update set name = excluded.name", (wa_id,)))
        self.assertSucceeds(self.db.fails(
            "update public.customers set name = 'Renamed' where tenant_id = app.current_tenant_id()"
            " and id = (select customer_id from public.conversations where id = %s)", (self.conv,)))
        self.assertSucceeds(self.db.fails(
            "update public.conversations set updated_at = now() where id = %s", (self.conv,)))

    def test_backend_delivery_state_transition_still_works(self):
        did, _ = self.db.delivery(self.conv)
        self.db.run("set constraints all immediate")
        self.db.as_backend(TENANT_ONE_ID)
        self.assertSucceeds(self.db.fails(
            "update public.quotation_deliveries set dispatch_state = 'suppressed' where id = %s", (did,)))

    def test_no_exposed_or_platform_role_can_delete_protected_tables(self):
        roles = [r for (r,) in self._all("select rolname from pg_roles where rolname = any(%s)",
                 (["app_backend", "anon", "authenticated", "service_role", "saas_platform_admin",
                   "saas_platform_provisioner"],))]
        for role in roles:
            for table in self.PROTECTED + ("public.tenants",):
                with self.subTest(role=role, table=table):
                    self.assertFalse(self.db.one("select has_table_privilege(%s, %s, 'DELETE')", (role, table))[0])

    def test_no_definer_function_reachable_by_backend_deletes_protected_rows(self):
        # No indirect path: a SECURITY DEFINER function executable by app_backend whose body
        # deletes from a protected table would bypass the revoke.
        rows = self._all(
            "select p.oid::regprocedure::text, p.prosrc from pg_proc p"
            " join pg_namespace n on n.oid = p.pronamespace"
            " where p.prosecdef and n.nspname in ('public', 'app')"
            " and has_function_privilege('app_backend', p.oid, 'EXECUTE')")
        pattern = re.compile(r"delete\s+from\s+(public\.)?(messages|quotation_deliveries|conversations|customers|tenants)\b",
                             re.IGNORECASE)
        offenders = [name for name, src in rows if pattern.search(src or "")]
        self.assertEqual(offenders, [])

    def _all(self, sql, params=()):
        self.db.cur.execute(sql, params)
        return self.db.cur.fetchall()

    def _fresh_tenant(self):
        tenant = str(uuid.uuid4())
        self.db.run("insert into public.tenants (id, name, slug, status) values (%s, 'F46', %s, 'active')",
                    (tenant, "f46-" + tenant[:8]))
        channel = str(self.db.one(
            "insert into public.tenant_channels (tenant_id, phone_number_id) values (%s, %s) returning id",
            (tenant, str(uuid.uuid4().int)[:15]))[0])
        customer = self.db.one("insert into public.customers (tenant_id, wa_id) values (%s, '254711000000')"
                               " returning id", (tenant,))[0]
        conv = str(self.db.one("insert into public.conversations (tenant_id, customer_id, channel_id)"
                               " values (%s, %s, %s) returning id", (tenant, customer, channel))[0])
        quotation = self.db.quotation(tenant)
        delivery = str(self.db.one(
            "insert into public.quotation_deliveries (tenant_id, quotation_id, channel_id, conversation_id,"
            " customer_wa_id, idempotency_key) values (%s, %s, %s, %s, '254711000000', 'f46') returning id",
            (tenant, quotation, channel, conv))[0])
        return tenant, channel, conv, delivery

    def test_channel_or_conversation_with_delivery_history_cannot_be_deleted(self):
        tenant, channel, conv, delivery = self._fresh_tenant()
        for sql, key in (("delete from public.conversations where id = %s", conv),
                         ("delete from public.tenant_channels where id = %s", channel)):
            with self.subTest(sql=sql):
                error = self.db.fails(sql, (key,))
                self.assertFails(error, "23503")
                self.assertIn(error.diag.constraint_name, ("quotation_deliveries_channel_tenant_fkey",
                                                           "quotation_deliveries_conversation_channel_fkey"))
        self.assertEqual(self.db.one(
            "select count(*) from public.quotation_deliveries where id = %s", (delivery,))[0], 1)

    def test_tenant_deletion_by_the_privileged_owner_still_removes_its_deliveries(self):
        tenant, channel, conv, delivery = self._fresh_tenant()

        def scenario():
            self.db.run("delete from public.tenants where id = %s", (tenant,))
            left = self.db.one("select count(*) from public.quotation_deliveries where id = %s", (delivery,))[0]
            assert left == 0, left
        self.assertSucceeds(self.db.fails(scenario, immediate=True))


# =====================================================================================
# Domains, claims and the insert guard (v4 section 1, v3 section 3)
# =====================================================================================
class DomainAndClaimTests(_DbTest):
    def test_unknown_states_policies_and_stages_are_rejected(self):
        mid, _ = self.db.message(self.conv)
        did, _ = self.db.delivery(self.conv)
        for sql, params in (
            ("update public.messages set dispatch_state = 'mystery' where id = %s", (mid,)),
            ("update public.messages set send_policy = 'sometimes' where id = %s", (mid,)),
            ("update public.messages set uncertain_stage = 'upload' where id = %s", (mid,)),
            ("update public.quotation_deliveries set dispatch_state = 'mystery' where id = %s", (did,)),
            ("update public.quotation_deliveries set send_policy = 'sometimes' where id = %s", (did,)),
            ("update public.quotation_deliveries set uncertain_stage = 'send' where id = %s", (did,)),
        ):
            self.assertFails(self.db.fails(sql, params), "23514")

    def test_sequenced_intent_requires_state_and_policy(self):
        def null_state():
            self.db.run(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                " body_text, dispatch_seq, send_policy) values (%s, %s, %s, 'outbound', 'assistant', 'x', 99, 'any_mode')",
                (TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, self.conv),
            )
        self.assertFails(self.db.fails(null_state), "23514")

    def test_intent_must_be_created_pending_and_unclaimed(self):
        def created_sent():
            self.db.run(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                " body_text, dispatch_seq, dispatch_state, send_policy) values"
                " (%s, %s, %s, 'outbound', 'assistant', 'x', 99, 'sent', 'any_mode')",
                (TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, self.conv),
            )
        self.assertFails(self.db.fails(created_sent), "23514", "created pending")

    def test_inbound_and_document_rows_cannot_be_sequenced(self):
        self.assertFails(self.db.fails(lambda: self.db.message(self.conv, message_type="document")), "23514")

    def test_source_event_requires_a_sequence(self):
        event = self.db.event()
        def correlated_legacy():
            self.db.run(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                " body_text, source_event_id) values (%s, %s, %s, 'outbound', 'assistant', 'x', %s)",
                (TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, self.conv, event),
            )
        self.assertFails(self.db.fails(correlated_legacy), "23514")

    def test_claim_token_and_expiry_are_paired_and_tied_to_dispatched(self):
        mid, _ = self.db.message(self.conv)
        self.assertFails(self.db.fails(
            "update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(),"
            " claim_generation = 1 where id = %s", (mid,)), "23514")  # expiry missing
        self.assertSucceeds(self.db.fails(
            "update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(),"
            " claim_generation = 1, claim_expires_at = clock_timestamp() + interval '1 minute' where id = %s", (mid,)))

    def test_claim_generation_must_increment_with_a_new_token(self):
        mid, _ = self.db.message(self.conv)
        self.assertFails(self.db.fails(
            "update public.messages set dispatch_state = 'dispatched', claim_token = gen_random_uuid(),"
            " claim_generation = 3, claim_expires_at = clock_timestamp() + interval '1 minute' where id = %s",
            (mid,)), "23514", "increment the generation")

    def test_cross_tenant_correlation_is_rejected(self):
        other_event = self.db.event(TENANT_TWO_ID)
        self.assertFails(self.db.commits(lambda: self.db.message(self.conv, event=other_event)), "23503")

    def test_delivery_intent_requires_conversation_and_channel(self):
        def no_channel():
            self.db.delivery(self.conv, channel_id=None)
        self.assertFails(self.db.fails(no_channel), "23514")


# =====================================================================================
# Transition guards (v3 section 3, v4 section 6, v6/v7 section 1)
# =====================================================================================
def _claim(db, table, row_id, state):
    db.run(
        f"update public.{table} set dispatch_state = %s, claim_token = gen_random_uuid(),"
        " claim_generation = claim_generation + 1, claim_expires_at = clock_timestamp() + interval '1 minute',"
        " dispatched_at = clock_timestamp() where id = %s",
        (state, row_id),
    )


class TransitionTests(_DbTest):
    def test_message_happy_path_and_terminal_finality(self):
        mid, _ = self.db.message(self.conv)
        _claim(self.db, "messages", mid, "dispatched")
        self.db.run(
            "update public.messages set dispatch_state = 'sent', provider_message_id = 'wamid.ok',"
            " claim_token = null, claim_expires_at = null, delivery_status = 'sent' where id = %s", (mid,))
        self.assertFails(self.db.fails(
            "update public.messages set dispatch_state = 'pending' where id = %s", (mid,)), "23514")
        # Receipts still update delivery_status on a terminal intent.
        self.assertSucceeds(self.db.fails(
            "update public.messages set delivery_status = 'read' where id = %s", (mid,)))

    def test_sent_requires_provider_id(self):
        mid, _ = self.db.message(self.conv)
        _claim(self.db, "messages", mid, "dispatched")
        self.assertFails(self.db.fails(
            "update public.messages set dispatch_state = 'sent', claim_token = null, claim_expires_at = null"
            " where id = %s", (mid,)), "23514", "provider message id")

    def test_uncertain_never_returns_to_pending_or_dispatched(self):
        mid, _ = self.db.message(self.conv)
        _claim(self.db, "messages", mid, "dispatched")
        self.db.run(
            "update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
            " claim_token = null, claim_expires_at = null where id = %s", (mid,))
        for target in ("pending", "sent", "failed", "suppressed"):
            extra = ", provider_message_id = 'wamid.x'" if target == "sent" else ""
            self.assertFails(self.db.fails(
                f"update public.messages set dispatch_state = '{target}', uncertain_stage = null{extra}"
                " where id = %s", (mid,)), "23514")

    def test_late_evidence_only_while_uncertain_and_set_once(self):
        mid, _ = self.db.message(self.conv)
        _claim(self.db, "messages", mid, "dispatched")
        self.assertFails(self.db.fails(
            "update public.messages set late_provider_message_id = 'wamid.late',"
            " late_provider_message_id_at = clock_timestamp() where id = %s", (mid,)), "23514")
        self.db.run(
            "update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
            " claim_token = null, claim_expires_at = null where id = %s", (mid,))
        self.db.run(
            "update public.messages set late_provider_message_id = 'wamid.late', late_evidence_generation = 1,"
            " late_provider_message_id_at = clock_timestamp() where id = %s", (mid,))
        self.assertFails(self.db.fails(
            "update public.messages set late_provider_message_id = 'wamid.other' where id = %s", (mid,)), "23514")
        self.assertEqual(self.db.one("select dispatch_state from public.messages where id = %s", (mid,))[0], "uncertain")

    def test_delivery_two_stage_happy_path(self):
        did, _ = self.db.delivery(self.conv)
        _claim(self.db, "quotation_deliveries", did, "upload_dispatched")
        self.db.run(
            "update public.quotation_deliveries set dispatch_state = 'uploaded', media_id = 'media.1',"
            " uploaded_at = clock_timestamp(), claim_token = null, claim_expires_at = null where id = %s", (did,))
        _claim(self.db, "quotation_deliveries", did, "document_dispatched")
        self.db.run(
            "update public.quotation_deliveries set dispatch_state = 'sent', provider_message_id = 'wamid.doc',"
            " claim_token = null, claim_expires_at = null where id = %s", (did,))
        self.assertEqual(self.db.one(
            "select claim_generation, media_id from public.quotation_deliveries where id = %s", (did,)), (2, "media.1"))

    def test_media_id_is_set_only_by_the_upload_outcome_and_never_rewritten(self):
        did, _ = self.db.delivery(self.conv)
        self.assertFails(self.db.fails(
            "update public.quotation_deliveries set media_id = 'media.x' where id = %s", (did,)), "23514")
        _claim(self.db, "quotation_deliveries", did, "upload_dispatched")
        self.db.run(
            "update public.quotation_deliveries set dispatch_state = 'uploaded', media_id = 'media.1',"
            " claim_token = null, claim_expires_at = null where id = %s", (did,))
        self.assertFails(self.db.fails(
            "update public.quotation_deliveries set media_id = 'media.2' where id = %s", (did,)), "23514")

    def test_uncertain_stage_must_match_the_claimed_stage(self):
        did, _ = self.db.delivery(self.conv)
        _claim(self.db, "quotation_deliveries", did, "upload_dispatched")
        self.assertFails(self.db.fails(
            "update public.quotation_deliveries set dispatch_state = 'uncertain', uncertain_stage = 'document',"
            " claim_token = null, claim_expires_at = null where id = %s", (did,)), "23514")
        self.assertSucceeds(self.db.fails(
            "update public.quotation_deliveries set dispatch_state = 'uncertain', uncertain_stage = 'upload',"
            " claim_token = null, claim_expires_at = null where id = %s", (did,)))

    def test_legacy_rows_are_untouched_by_the_guards(self):
        legacy = self.db.legacy_message(self.conv)
        self.assertSucceeds(self.db.fails(
            "update public.messages set delivery_status = 'sent', provider_message_id = 'wamid.legacy'"
            " where id = %s", (legacy,)))
        did, _ = self.db.delivery(self.conv, seq=None)
        self.assertSucceeds(self.db.fails(
            "update public.quotation_deliveries set delivery_status = 'sent', media_id = 'm',"
            " provider_message_id = 'wamid.l' where id = %s", (did,)))
        self.assertFails(self.db.fails(
            "update public.messages set dispatch_state = 'pending', dispatch_seq = 1, send_policy = 'any_mode'"
            " where id = %s", (legacy,)), "23514")


# =====================================================================================
# Reconciliation audit (v4 section 5, v5 section 2, v6 section 1, v7 sections 1-2)
# =====================================================================================
class ReconciliationTests(_DbTest):
    def _uncertain_message(self, conv=None):
        mid, seq = self.db.message(conv or self.conv)
        _claim(self.db, "messages", mid, "dispatched")
        self.db.run(
            "update public.messages set dispatch_state = 'uncertain', uncertain_stage = 'send',"
            " claim_token = null, claim_expires_at = null where id = %s", (mid,))
        return mid, seq

    def _uncertain_upload(self, late_media=None):
        did, seq = self.db.delivery(self.conv)
        _claim(self.db, "quotation_deliveries", did, "upload_dispatched")
        self.db.run(
            "update public.quotation_deliveries set dispatch_state = 'uncertain', uncertain_stage = 'upload',"
            " claim_token = null, claim_expires_at = null where id = %s", (did,))
        if late_media:
            self.db.run(
                "update public.quotation_deliveries set late_media_id = %s, late_media_id_at = clock_timestamp(),"
                " late_evidence_generation = 1 where id = %s", (late_media, did))
        return did, seq

    def _audit(self, *, kind, source, seq, stage, to_state, reason, user, role, evidence=None,
               tenant=TENANT_ONE_ID, conv=None):
        return str(self.db.one(
            "insert into public.dispatch_reconciliation_events (tenant_id, conversation_id, source_kind, source_id,"
            " dispatch_seq, from_state, from_stage, to_state, actor_user_id, actor_role, reason_code, evidence)"
            " values (%s, %s, %s, %s, %s, 'uncertain', %s, %s, %s, %s, %s, %s::jsonb) returning id",
            (tenant, conv or self.conv, kind, source, seq, stage, to_state, user, role, reason,
             json.dumps(evidence or {})),
        )[0])

    # ---- happy paths -------------------------------------------------------------
    def test_member_reconciles_message_to_sent_with_promoted_provider_id(self):
        mid, seq = self._uncertain_message()
        self.db.run(
            "update public.messages set late_provider_message_id = 'wamid.late', late_evidence_generation = 1,"
            " late_provider_message_id_at = clock_timestamp() where id = %s", (mid,))
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        audit = self._audit(kind="message", source=mid, seq=seq, stage="send", to_state="sent",
                            reason="provider_evidence", user=TENANT_ONE_STAFF_USER_ID, role="staff",
                            evidence={"late_provider_message_id": "wamid.late",
                                      "promoted_provider_message_id": "wamid.late",
                                      "late_evidence_generation": 1})
        self.db.run(
            "update public.messages set dispatch_state = 'sent', uncertain_stage = null,"
            " provider_message_id = 'wamid.late', last_reconciliation_event_id = %s where id = %s", (audit, mid))
        self.assertEqual(self.db.one("select dispatch_state, provider_message_id from public.messages where id = %s",
                                     (mid,)), ("sent", "wamid.late"))

    def test_r1_resume_after_upload_promotes_exact_late_media(self):
        did, seq = self._uncertain_upload("media.late")
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        audit = self._audit(kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="uploaded",
                            reason="resume_after_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner",
                            evidence={"late_media_id": "media.late", "promoted_media_id": "media.late",
                                      "late_evidence_generation": 1})
        self.db.run(
            "update public.quotation_deliveries set dispatch_state = 'uploaded', uncertain_stage = null,"
            " media_id = late_media_id, last_reconciliation_event_id = %s where id = %s", (audit, did))
        self.assertEqual(self.db.one(
            "select dispatch_state, media_id, late_media_id from public.quotation_deliveries where id = %s", (did,)),
            ("uploaded", "media.late", "media.late"))

    def test_a1_active_owner_abandons_uncertain_upload(self):
        did, seq = self._uncertain_upload()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        audit = self._audit(kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="failed",
                            reason="operator_abandoned_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner")
        self.db.run(
            "update public.quotation_deliveries set dispatch_state = 'failed', uncertain_stage = null,"
            " last_reconciliation_event_id = %s where id = %s", (audit, did))
        self.assertEqual(self.db.one(
            "select dispatch_state, media_id from public.quotation_deliveries where id = %s", (did,)), ("failed", None))
        # A11: a failed (terminal) delivery can never return to a claimable state.
        for target in ("pending", "uploaded"):
            self.assertFails(self.db.fails(
                f"update public.quotation_deliveries set dispatch_state = '{target}' where id = %s", (did,)), "23514")

    # ---- forbidden resolutions ---------------------------------------------------
    def test_r2_resume_without_late_media_is_rejected(self):
        did, seq = self._uncertain_upload()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="uploaded",
            reason="resume_after_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner")), "23514")

    def test_r3_promoted_media_must_equal_late_media(self):
        did, seq = self._uncertain_upload("media.late")
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="uploaded",
            reason="resume_after_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner",
            evidence={"late_media_id": "media.late", "promoted_media_id": "media.other"})), "23514")
        audit = self._audit(kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="uploaded",
                            reason="resume_after_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner",
                            evidence={"late_media_id": "media.late", "promoted_media_id": "media.late"})
        # The source update cannot set a different media id than the audited promotion.
        self.db.reset()
        self.assertFails(self.db.fails(
            "update public.quotation_deliveries set dispatch_state = 'uploaded', uncertain_stage = null,"
            " media_id = 'media.other', last_reconciliation_event_id = %s where id = %s", (audit, did)), "23514")

    def test_r4_r5_pending_is_never_a_reconciliation_target(self):
        did, seq = self._uncertain_upload("media.late")
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="pending",
            reason="resume_after_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner")), "23514")
        self.db.reset()
        self.assertFails(self.db.fails(
            "update public.quotation_deliveries set dispatch_state = 'pending', uncertain_stage = null"
            " where id = %s", (did,)), "23514")

    def test_r6_a7_upload_stage_cannot_be_sent_or_customer_confirmed(self):
        did, seq = self._uncertain_upload()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        for to_state, reason in (("sent", "customer_confirmed_received"),
                                 ("failed", "customer_confirmed_not_received")):
            self.assertFails(self.db.fails(lambda: self._audit(
                kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state=to_state,
                reason=reason, user=TENANT_ONE_OWNER_USER_ID, role="owner")), "23514")

    def test_a8_abandonment_only_for_upload_stage_failed(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="message", source=mid, seq=seq, stage="send", to_state="failed",
            reason="operator_abandoned_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner")), "23514")

    def test_a9_abandonment_cannot_carry_promotion(self):
        did, seq = self._uncertain_upload("media.late")
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="failed",
            reason="operator_abandoned_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner",
            evidence={"late_media_id": "media.late", "promoted_media_id": "media.late"})), "23514")

    def test_a12_abandonment_keeps_late_media_as_evidence(self):
        did, seq = self._uncertain_upload("media.late")
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        audit = self._audit(kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="failed",
                            reason="operator_abandoned_upload", user=TENANT_ONE_OWNER_USER_ID, role="owner",
                            evidence={"late_media_id": "media.late", "late_evidence_generation": 1})
        self.db.run(
            "update public.quotation_deliveries set dispatch_state = 'failed', uncertain_stage = null,"
            " last_reconciliation_event_id = %s where id = %s", (audit, did))
        self.assertEqual(self.db.one(
            "select media_id, late_media_id from public.quotation_deliveries where id = %s", (did,)),
            (None, "media.late"))

    def test_r11_mismatched_reason_and_state_pairs_are_rejected(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        for to_state, reason in (("failed", "provider_evidence"), ("suppressed", "customer_confirmed_received"),
                                 ("sent", "message_no_longer_needed"), ("uploaded", "resume_after_upload")):
            self.assertFails(self.db.fails(lambda: self._audit(
                kind="message", source=mid, seq=seq, stage="send", to_state=to_state,
                reason=reason, user=TENANT_ONE_OWNER_USER_ID, role="owner")), "23514", None)

    def test_r12_uncertain_exit_without_audit_is_rejected(self):
        mid, _ = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(
            "update public.messages set dispatch_state = 'suppressed', uncertain_stage = null where id = %s",
            (mid,)), "23514", "audited reconciliation")

    def test_audit_for_a_different_row_cannot_be_reused(self):
        # The second uncertain intent lives in another conversation: since 0050 (H1) a conversation
        # cannot have a second claimed intent behind an uncertain one.
        mid, seq = self._uncertain_message()
        other_conv = self.db.conversation()
        other, other_seq = self._uncertain_message(other_conv)
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        audit = self._audit(kind="message", source=other, seq=other_seq, stage="send", to_state="suppressed",
                            reason="message_no_longer_needed", user=TENANT_ONE_OWNER_USER_ID, role="owner",
                            conv=other_conv)
        self.assertFails(self.db.fails(
            "update public.messages set dispatch_state = 'suppressed', uncertain_stage = null,"
            " last_reconciliation_event_id = %s where id = %s", (audit, mid)), "23514", "does not match")

    # ---- actor -------------------------------------------------------------------
    def test_a2_staff_cannot_abandon(self):
        did, seq = self._uncertain_upload()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        error = self.db.fails(lambda: self._audit(
            kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="failed",
            reason="operator_abandoned_upload", user=TENANT_ONE_STAFF_USER_ID, role="staff"))
        # Refused by the actor trigger (owner-only abandonment); the CHECK binding
        # actor_role = 'owner' would refuse it too, but BEFORE triggers run first.
        self.assertFails(error, "42501", "only an active owner")
        error = self.db.fails(lambda: self._audit(
            kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="failed",
            reason="operator_abandoned_upload", user=TENANT_ONE_STAFF_USER_ID, role="owner"))
        self.assertFails(error, "42501")  # A5: forged owner role refused by the actor trigger

    def test_a3_invited_or_disabled_owner_is_rejected(self):
        did, seq = self._uncertain_upload()
        for status in ("invited", "disabled"):
            self.db.reset()
            user = self.db.member(TENANT_ONE_ID, "owner", status)
            self.db.as_backend(TENANT_ONE_ID, user)
            self.assertFails(self.db.fails(lambda: self._audit(
                kind="quotation_delivery", source=did, seq=seq, stage="upload", to_state="failed",
                reason="operator_abandoned_upload", user=user, role="owner")), "42501")

    def test_a4_actor_must_be_the_verified_subject(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
            reason="message_no_longer_needed", user=TENANT_ONE_OWNER_USER_ID, role="owner")), "42501")
        self.db.reset()
        self.db.as_backend(TENANT_ONE_ID, None)  # worker / platform context: no identity
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
            reason="message_no_longer_needed", user=TENANT_ONE_OWNER_USER_ID, role="owner")), "42501")

    def test_a6_h13_member_of_another_tenant_or_tenant_mismatch(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_TWO_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
            reason="message_no_longer_needed", user=TENANT_TWO_OWNER_USER_ID, role="owner")), "42501")
        self.db.reset()
        self.db.as_backend(TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID)
        error = self.db.fails(lambda: self._audit(
            kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
            reason="message_no_longer_needed", user=TENANT_TWO_OWNER_USER_ID, role="owner",
            tenant=TENANT_ONE_ID))
        self.assertFails(error)
        self.assertIn(_code_of(error), {"42501"})

    def test_a13_admin_role_does_not_exist(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
            reason="message_no_longer_needed", user=TENANT_ONE_OWNER_USER_ID, role="admin")), "42501")
        # Independently of the trigger, the domain itself excludes 'admin'.
        definition = self.db.one(
            "select pg_get_constraintdef(oid) from pg_constraint"
            " where conname = 'dispatch_reconciliation_events_actor_role'")[0]
        self.assertIn("'owner'", definition)
        self.assertIn("'staff'", definition)
        self.assertNotIn("admin", definition)

    # ---- evidence ----------------------------------------------------------------
    def test_evidence_allow_list_grammar_and_size(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)

        def attempt(evidence, reason="customer_confirmed_received"):
            return self.db.fails(lambda: self._audit(
                kind="message", source=mid, seq=seq, stage="send", to_state="sent", reason=reason,
                user=TENANT_ONE_OWNER_USER_ID, role="owner", evidence=evidence))

        for bad in ({"note": "x"}, {"body": "hello"}, {"phone": "254700000000"},
                    {"late_provider_message_id": "has space"}, {"late_provider_message_id": "x" * 129},
                    {"late_receipt_status": "seen"}, {"late_evidence_generation": "1"},
                    {"late_evidence_generation": 0}, {"late_media_id": ["a"]}):
            self.assertFails(attempt(bad), "23514", None)
        self.assertSucceeds(attempt({"late_provider_message_id": "wamid.HBgM+/=", "late_receipt_status": "read",
                                     "late_evidence_generation": 2}))
        self.assertFails(self.db.fails(
            "insert into public.dispatch_reconciliation_events (tenant_id, conversation_id, source_kind, source_id,"
            " dispatch_seq, from_state, from_stage, to_state, actor_user_id, actor_role, reason_code, evidence)"
            " values (%s, %s, 'message', %s, %s, 'uncertain', 'send', 'sent', %s, 'owner',"
            " 'customer_confirmed_received', '[]'::jsonb)",
            (TENANT_ONE_ID, self.conv, mid, seq, TENANT_ONE_OWNER_USER_ID)), "23514")

    def test_no_reason_text_and_no_other_reason(self):
        columns = {r[0] for r in (self.db.cur.execute(
            "select column_name from information_schema.columns where table_name = 'dispatch_reconciliation_events'"
        ) or self.db.cur).fetchall()}
        self.assertNotIn("reason_text", columns)
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertFails(self.db.fails(lambda: self._audit(
            kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
            reason="other", user=TENANT_ONE_OWNER_USER_ID, role="owner")), "23514")

    # ---- immutability and retention ---------------------------------------------
    def test_audit_is_insert_only_for_backend_and_owner(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        audit = self._audit(kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
                            reason="message_no_longer_needed", user=TENANT_ONE_OWNER_USER_ID, role="owner")
        for sql in ("update public.dispatch_reconciliation_events set reason_code = 'provider_evidence' where id = %s",
                    "delete from public.dispatch_reconciliation_events where id = %s"):
            self.assertFails(self.db.fails(sql, (audit,)), "42501")  # app_backend: no grant
        self.assertFails(self.db.fails("truncate public.dispatch_reconciliation_events"), "42501")
        self.db.reset()  # superuser / owner: refused by the triggers
        for sql in ("update public.dispatch_reconciliation_events set reason_code = 'provider_evidence' where id = %s",
                    "delete from public.dispatch_reconciliation_events where id = %s"):
            self.assertFails(self.db.fails(sql, (audit,)), "42501", "append-only")
        # A plain TRUNCATE is refused by PostgreSQL itself (the table is referenced by
        # messages / quotation_deliveries); TRUNCATE ... CASCADE passes that check and is
        # then refused by the statement trigger.
        self.assertFails(self.db.fails("truncate public.dispatch_reconciliation_events"), "0A000")
        self.db.run("set constraints all immediate")  # flush pending deferred checks first
        self.assertFails(self.db.fails("truncate public.dispatch_reconciliation_events cascade"),
                         "42501", "append-only")
        self.assertEqual(self.db.one(
            "select count(*) from public.dispatch_reconciliation_events where id = %s", (audit,))[0], 1)

    def test_conversation_with_audit_history_cannot_be_deleted(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self._audit(kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
                    reason="message_no_longer_needed", user=TENANT_ONE_OWNER_USER_ID, role="owner")
        self.db.reset()
        self.assertFails(self.db.fails("delete from public.conversations where id = %s", (self.conv,)), "23503")

    def test_audit_rows_are_tenant_isolated(self):
        mid, seq = self._uncertain_message()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self._audit(kind="message", source=mid, seq=seq, stage="send", to_state="suppressed",
                    reason="message_no_longer_needed", user=TENANT_ONE_OWNER_USER_ID, role="owner")
        self.db.reset()
        self.db.as_backend(TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID)
        self.assertEqual(self.db.one(
            "select count(*) from public.dispatch_reconciliation_events where conversation_id = %s", (self.conv,))[0], 0)


# =====================================================================================
# app.active_member_role: H1-H14 (design v8 section 1.2)
# =====================================================================================
class ActiveMemberRoleTests(_DbTest):
    def role(self, target):
        return self.db.one("select app.active_member_role(%s)", (target,))[0]

    def test_h1_cross_tenant_query_returns_null(self):
        user = self.db.member(TENANT_ONE_ID, "staff")
        self.db.run("insert into public.tenant_users (tenant_id, user_id, role, status) values (%s, %s, 'owner', 'active')",
                    (TENANT_TWO_ID, user))
        self.db.as_backend(TENANT_ONE_ID, user)
        self.assertIsNone(self.role(TENANT_TWO_ID))
        self.assertEqual(self.role(TENANT_ONE_ID), "staff")

    def test_h2_member_only_elsewhere(self):
        self.db.as_backend(TENANT_ONE_ID, TENANT_TWO_OWNER_USER_ID)
        self.assertIsNone(self.role(TENANT_ONE_ID))

    def test_h3_no_tenant_context(self):
        self.db.as_backend(None, TENANT_ONE_OWNER_USER_ID)
        self.assertIsNone(self.role(TENANT_ONE_ID))

    def test_h4_no_identity(self):
        self.db.as_backend(TENANT_ONE_ID, None)
        self.assertIsNone(self.role(TENANT_ONE_ID))

    def test_h5_h6_invited_and_disabled(self):
        for status in ("invited", "disabled"):
            self.db.reset()
            user = self.db.member(TENANT_ONE_ID, "owner", status)
            self.db.as_backend(TENANT_ONE_ID, user)
            self.assertIsNone(self.role(TENANT_ONE_ID), status)

    def test_h7_h8_active_owner_and_staff(self):
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertEqual(self.role(TENANT_ONE_ID), "owner")
        self.db.reset()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.role(TENANT_ONE_ID), "staff")

    def test_h9_null_target(self):
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertIsNone(self.role(None))

    def test_h10_malformed_identity_raises(self):
        self.db.run("set local role app_backend")
        self.db.run("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
        self.db.run("select set_config('request.jwt.claims', %s, true)", (json.dumps({"sub": "not-a-uuid"}),))
        self.assertFails(self.db.fails("select app.active_member_role(%s)", (TENANT_ONE_ID,)), "22P02")

    def test_h11_exposed_roles_cannot_execute(self):
        for role in ("anon", "authenticated", "saas_platform_admin"):
            if not self.db.one("select exists (select 1 from pg_roles where rolname = %s)", (role,))[0]:
                continue
            self.db.reset()
            self.db.run(f"set local role {role}")
            self.assertFails(self.db.fails("select app.active_member_role(%s)", (TENANT_ONE_ID,)), "42501", None)

    def test_h12_catalogue_properties(self):
        owner, secdef, config, volatility = self.db.one(
            "select pg_get_userbyid(proowner), prosecdef, proconfig, provolatile from pg_proc"
            " where oid = to_regprocedure('app.active_member_role(uuid)')")
        self.assertEqual((owner, secdef, config, volatility),
                         ("saas_platform_provisioner", True, ["search_path=pg_catalog, pg_temp"], "s"))

    def test_helper_cannot_enumerate_other_members(self):
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        self.db.cur.execute("select app.active_member_role(%s)", (TENANT_ONE_ID,))
        self.assertEqual(len(self.db.cur.fetchall()), 1)


# =====================================================================================
# Inbound lease guards and channel references
# =====================================================================================
class InboundLeaseTests(_DbTest):
    # The 0046 rules exercised on event shapes that 0048's lease timing guard admits: a new-path
    # lease (I2 + U2) and a commit that carries the commit witness (0048 item 11). The 0046 rules
    # themselves are unchanged; the 0048 rules are proven in test_s6_0048_lease_guard.py.
    COMMIT = ("update public.whatsapp_webhook_events set status = 'business_committed', lease_token = null,"
              " lease_expires_at = null, lease_commit_token = lease_token")

    def _leased(self):
        return self.db.leased_event()

    def test_business_committed_requires_count_and_reason(self):
        event = self._leased()
        self.assertFails(self.db.fails(self.COMMIT + " where id = %s", (event,)), "23514")
        self.assertSucceeds(self.db.fails(
            self.COMMIT + ", business_committed_at = clock_timestamp(),"
            " business_committed_reason = 'normal', outbound_intent_count = 0 where id = %s", (event,)))

    def test_committed_event_is_never_reinterpreted(self):
        event = self._leased()
        self.db.run(
            self.COMMIT + ", business_committed_at = clock_timestamp(),"
            " business_committed_reason = 'normal', outbound_intent_count = 0 where id = %s", (event,))
        for target in ("processing", "failed", "ignored"):
            self.assertFails(self.db.fails(
                "update public.whatsapp_webhook_events set status = %s where id = %s", (target, event)), "23514")
        self.db.run("update public.whatsapp_webhook_events set status = 'processed' where id = %s", (event,))
        self.assertFails(self.db.fails(
            "update public.whatsapp_webhook_events set status = 'processing' where id = %s", (event,)), "23514")

    def test_lease_generation_rules(self):
        event = self._leased()
        self.assertFails(self.db.fails(
            "update public.whatsapp_webhook_events set lease_token = gen_random_uuid() where id = %s", (event,)),
            "23514")
        self.assertFails(self.db.fails(
            "update public.whatsapp_webhook_events set lease_generation = 0 where id = %s", (event,)), "23514")
        # Park (shorten while unexpired, 0048 U1), then claim with the next generation (U2).
        self.db.run("update public.whatsapp_webhook_events set lease_expires_at = clock_timestamp() where id = %s",
                    (event,))
        self.assertSucceeds(self.db.fails(
            "update public.whatsapp_webhook_events set lease_token = gen_random_uuid(),"
            " lease_generation = lease_generation + 1, processing_attempts = processing_attempts + 1,"
            " lease_expires_at = clock_timestamp() + interval '30 seconds' where id = %s", (event,)))

    def test_lease_only_while_processing(self):
        event = self.db.event(status="processed")
        self.assertFails(self.db.fails(
            "update public.whatsapp_webhook_events set lease_token = gen_random_uuid(), lease_generation = 1,"
            " lease_expires_at = clock_timestamp() where id = %s", (event,)), "23514")

    def test_legacy_processing_event_is_valid(self):
        event = self.db.event()
        self.assertEqual(self.db.one(
            "select lease_token, lease_generation from public.whatsapp_webhook_events where id = %s", (event,)),
            (None, 0))


class ChannelReferenceTests(_DbTest):
    def test_delivery_channel_must_belong_to_the_tenant(self):
        def scenario():
            self.db.delivery(self.conv, channel_id=TENANT_TWO_CHANNEL_ID)
        self.assertFails(self.db.fails(scenario), "23503")

    def test_delivery_channel_must_be_the_conversations_channel(self):
        other = str(self.db.one(
            "insert into public.tenant_channels (tenant_id, channel_type, phone_number_id, status, is_default)"
            " values (%s, 'whatsapp', %s, 'active', false) returning id",
            (TENANT_ONE_ID, "s6-phone-" + uuid.uuid4().hex[:8]))[0])
        self.assertFails(self.db.fails(lambda: self.db.delivery(self.conv, channel_id=other)), "23503")

    def test_legacy_unsequenced_delivery_without_channel_is_allowed(self):
        self.assertSucceeds(self.db.fails(lambda: self.db.delivery(self.conv, seq=None, channel_id=None)))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
