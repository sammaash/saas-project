"""Phase 1, S3: migration 0045 (conversation_state + handover reasons).

Proves the approved design (spec §5): structure, constraints, FORCE RLS with
app_backend-only policies, grants (SELECT/INSERT/UPDATE, no DELETE), no grant to any
Supabase-exposed role or to saas_platform_admin (DP-8), tenant isolation, FK cascade,
and the two added handover reasons. Every database test runs in one transaction that
is rolled back: rows are created as the superuser, then the session switches to the
role under test with ``set local role``.
"""

from __future__ import annotations

import contextlib
import re
import unittest
import uuid
from pathlib import Path

from psycopg import errors

try:
    from .saas_test_support import (
        AUTHENTICATED_INACCESSIBLE_TABLES,
        TENANT_ONE_ID,
        TENANT_SCOPED_TABLES,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
    )
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        AUTHENTICATED_INACCESSIBLE_TABLES,
        TENANT_ONE_ID,
        TENANT_SCOPED_TABLES,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
    )

MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "0045_conversation_state.sql"
REASONS = ("unlisted_product", "unavailable_variant", "custom_order", "customer_request",
           "quotation_request", "delivery_charge")


def _code(path: Path) -> str:
    """SQL without comments, so prose cannot satisfy or trip a check."""
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


# =====================================================================================
# Static: the file itself
# =====================================================================================
class Migration0045FileTests(unittest.TestCase):
    def test_file_is_0045_and_in_sequence(self):
        # S6 (0046) follows 0045; this asserts 0045's place in the chain rather than
        # that it is the newest file, which stopped being true when 0046 was added.
        files = sorted(p.name for p in MIGRATION.parent.glob("*.sql"))
        index = files.index("0045_conversation_state.sql")
        self.assertTrue(files[index - 1].startswith("0044_"))
        self.assertTrue(files[index + 1].startswith("0046_"))

    def test_security_statements_are_present(self):
        code = _code(MIGRATION)
        self.assertRegex(code, r"alter table public\.conversation_state enable row level security;")
        self.assertRegex(code, r"alter table public\.conversation_state force row level security;")
        self.assertRegex(code, r"grant select, insert, update on public\.conversation_state to app_backend;")
        self.assertRegex(code, r"revoke all on public\.conversation_state from public, anon, authenticated;")

    def test_no_delete_and_no_grant_to_any_other_role(self):
        code = _code(MIGRATION)
        grants = re.findall(r"\bgrant\b([^;]*);", code, re.I)
        self.assertEqual(len(grants), 1, grants)
        self.assertNotIn("delete", grants[0].lower())
        self.assertNotRegex(code, r"saas_platform_admin|saas_platform_provisioner")
        self.assertNotRegex(code, r"\bgrant\b[^;]*\bto\b[^;]*\b(anon|authenticated|service_role)\b")

    def test_additive_only(self):
        code = _code(MIGRATION).lower()
        for forbidden in ("drop table", "drop column", "truncate", "delete from", "update public."):
            self.assertNotIn(forbidden, code)
        # The only object altered besides the new table is the handover reason check.
        altered = set(re.findall(r"alter table (public\.\w+)", code))
        self.assertEqual(altered, {"public.conversation_state", "public.handover_requests"})

    def test_reason_check_is_replaced_not_valid_then_validated(self):
        code = _code(MIGRATION)
        drop = code.index("drop constraint handover_requests_reason_check")
        add = code.index("add constraint handover_requests_reason_check")
        validate = code.index("validate constraint handover_requests_reason_check")
        self.assertLess(drop, add)
        self.assertLess(add, validate)
        self.assertRegex(code[add:validate], r"not valid")

    def test_registries_name_the_table(self):
        from platform_admin.config import REQUIRED_SCHEMA

        self.assertIn(("public.conversation_state", ("state", "revision")), REQUIRED_SCHEMA)
        self.assertIn(("conversation_state", "tenant_id"), TENANT_SCOPED_TABLES)
        self.assertIn("conversation_state", AUTHENTICATED_INACCESSIBLE_TABLES)


# =====================================================================================
# Database
# =====================================================================================
class _Fixture:
    def __init__(self, cursor):
        self.cursor = cursor

    def conversation(self, tenant_id: str) -> tuple[str, str]:
        """A fresh customer and conversation in ``tenant_id`` -> (customer_id, conversation_id)."""
        cur = self.cursor
        cur.execute("select id from public.tenant_channels where tenant_id = %s limit 1", (tenant_id,))
        channel_id = cur.fetchone()[0]
        wa_id = "2547" + uuid.uuid4().hex[:8]
        cur.execute(
            "insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
            (tenant_id, wa_id),
        )
        customer_id = cur.fetchone()[0]
        cur.execute(
            "insert into public.conversations (tenant_id, customer_id, channel_id) "
            "values (%s, %s, %s) returning id",
            (tenant_id, customer_id, channel_id),
        )
        return str(customer_id), str(cur.fetchone()[0])

    def state(self, tenant_id: str, conversation_id: str, state: str = '{"items": []}') -> None:
        self.cursor.execute(
            "insert into public.conversation_state (tenant_id, conversation_id, state) "
            "values (%s, %s, %s::jsonb)",
            (tenant_id, conversation_id, state),
        )


class _DbCase(SaasDatabaseTestCase):
    @contextlib.contextmanager
    def tx(self):
        with self.superuser() as cursor:
            yield cursor, _Fixture(cursor)

    @staticmethod
    def act_as(cursor, role: str, tenant_id: str | None = None) -> None:
        cursor.execute(f"set local role {role}")
        cursor.execute("select set_config('app.tenant_id', %s, true)", (tenant_id or "",))

    @contextlib.contextmanager
    def raises(self, cursor, error):
        cursor.execute("savepoint s3")
        with self.assertRaises(error):
            yield
        cursor.execute("rollback to savepoint s3")


class ConversationStateStructureTests(_DbCase):
    def test_columns_types_defaults_and_nullability(self):
        with self.tx() as (cur, _):
            cur.execute(
                "select column_name, data_type, is_nullable, column_default "
                "from information_schema.columns "
                "where table_schema = 'public' and table_name = 'conversation_state'"
            )
            cols = {name: (dtype, nullable, default or "") for name, dtype, nullable, default in cur.fetchall()}
        self.assertEqual(set(cols), {"tenant_id", "conversation_id", "state", "revision",
                                     "created_at", "updated_at"})
        self.assertEqual(cols["tenant_id"][:2], ("uuid", "NO"))
        self.assertEqual(cols["conversation_id"][:2], ("uuid", "NO"))
        self.assertEqual(cols["state"][:2], ("jsonb", "NO"))
        self.assertIn("'{}'::jsonb", cols["state"][2])
        self.assertEqual(cols["revision"][:2], ("integer", "NO"))
        self.assertEqual(cols["revision"][2], "0")
        for col in ("created_at", "updated_at"):
            self.assertEqual(cols[col][:2], ("timestamp with time zone", "NO"))
            self.assertIn("now()", cols[col][2])

    def test_keys_constraints_index_and_trigger(self):
        with self.tx() as (cur, _):
            cur.execute(
                "select conname, contype, pg_get_constraintdef(oid) from pg_constraint "
                "where conrelid = 'public.conversation_state'::regclass"
            )
            cons = {name: (kind, definition) for name, kind, definition in cur.fetchall()}
            cur.execute("select indexname from pg_indexes where schemaname = 'public' "
                        "and tablename = 'conversation_state'")
            indexes = {row[0] for row in cur.fetchall()}
            cur.execute("select tgname from pg_trigger where tgrelid = "
                        "'public.conversation_state'::regclass and not tgisinternal")
            triggers = {row[0] for row in cur.fetchall()}
            cur.execute("select pg_get_indexdef('public.conversation_state_tenant_updated_idx'::regclass)")
            index_def = cur.fetchone()[0]

        pk = [d for k, d in cons.values() if k == "p"]
        self.assertEqual(pk, ["PRIMARY KEY (tenant_id, conversation_id)"])
        fk = cons["conversation_state_conversation_fk"][1]
        self.assertEqual(fk, "FOREIGN KEY (conversation_id, tenant_id) REFERENCES "
                             "conversations(id, tenant_id) ON DELETE CASCADE")
        tenant_fk = [d for k, d in cons.values() if k == "f" and "tenants(id)" in d]
        self.assertEqual(tenant_fk, ["FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE CASCADE"])
        self.assertIn("jsonb_typeof(state) = 'object'", cons["conversation_state_state_object"][1])
        self.assertIn("65536", cons["conversation_state_state_size"][1])
        self.assertIn("revision >= 0", cons["conversation_state_revision_check"][1])
        self.assertIn("conversation_state_tenant_updated_idx", indexes)
        self.assertIn("(tenant_id, updated_at)", index_def)
        self.assertEqual(triggers, {"conversation_state_set_updated_at"})

    def test_rls_enabled_and_forced_with_app_backend_policies_only(self):
        with self.tx() as (cur, _):
            cur.execute("select relrowsecurity, relforcerowsecurity from pg_class "
                        "where oid = 'public.conversation_state'::regclass")
            self.assertEqual(cur.fetchone(), (True, True))
            cur.execute("select policyname, cmd, roles::text, qual, with_check from pg_policies "
                        "where schemaname = 'public' and tablename = 'conversation_state'")
            policies = {row[0]: row[1:] for row in cur.fetchall()}
        self.assertEqual(set(policies), {"conversation_state_backend_select",
                                         "conversation_state_backend_all"})
        for name, (cmd, roles, qual, with_check) in policies.items():
            with self.subTest(policy=name):
                self.assertEqual(roles, "{app_backend}")
                self.assertIn("current_tenant_id()", qual)
        self.assertEqual(policies["conversation_state_backend_select"][0], "SELECT")
        self.assertEqual(policies["conversation_state_backend_all"][0], "ALL")
        self.assertIn("current_tenant_id()", policies["conversation_state_backend_all"][3])


class ConversationStatePrivilegeTests(_DbCase):
    PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")

    def _held(self, cur, role):
        cur.execute("select 1 from pg_roles where rolname = %s", (role,))
        if cur.fetchone() is None:
            return None
        return {p for p in self.PRIVS
                if self._has(cur, role, p)}

    @staticmethod
    def _has(cur, role, privilege):
        cur.execute("select has_table_privilege(%s, 'public.conversation_state', %s)",
                    (role, privilege))
        return cur.fetchone()[0]

    def test_app_backend_holds_select_insert_update_only(self):
        with self.tx() as (cur, _):
            self.assertEqual(self._held(cur, "app_backend"), {"SELECT", "INSERT", "UPDATE"})

    def test_no_exposed_or_platform_role_holds_anything(self):
        with self.tx() as (cur, _):
            for role in ("anon", "authenticated", "service_role", "saas_platform_admin",
                         "saas_platform_provisioner"):
                with self.subTest(role=role):
                    held = self._held(cur, role)
                    if held is None:
                        continue  # role not present in this cluster
                    self.assertEqual(held, set(), f"{role} must hold nothing")
            cur.execute("select relacl::text from pg_class "
                        "where oid = 'public.conversation_state'::regclass")
            acl = cur.fetchone()[0] or ""
            self.assertNotRegex(acl, r"(^|[{,])=", "PUBLIC must hold nothing")

    def test_platform_admin_cannot_read_or_write(self):
        with self.tx() as (cur, fx):
            _, conv = fx.conversation(TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv)
            self.act_as(cur, "saas_platform_admin", TENANT_ONE_ID)
            with self.raises(cur, errors.InsufficientPrivilege):
                cur.execute("select count(*) from public.conversation_state")
            with self.raises(cur, errors.InsufficientPrivilege):
                cur.execute("update public.conversation_state set revision = 1")

    def test_authenticated_dashboard_role_cannot_read(self):
        with self.tx() as (cur, _):
            self.act_as(cur, "authenticated", TENANT_ONE_ID)
            with self.raises(cur, errors.InsufficientPrivilege):
                cur.execute("select count(*) from public.conversation_state")


class ConversationStateIsolationTests(_DbCase):
    def _two_tenants(self, cur, fx):
        _, conv1 = fx.conversation(TENANT_ONE_ID)
        _, conv2 = fx.conversation(TENANT_TWO_ID)
        fx.state(TENANT_ONE_ID, conv1, '{"owner": "one"}')
        fx.state(TENANT_TWO_ID, conv2, '{"owner": "two"}')
        return conv1, conv2

    def test_backend_sees_and_updates_only_its_own_tenant(self):
        with self.tx() as (cur, fx):
            conv1, conv2 = self._two_tenants(cur, fx)
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            cur.execute("select tenant_id::text, state->>'owner' from public.conversation_state "
                        "where conversation_id = any(%s::uuid[])", ([conv1, conv2],))
            self.assertEqual(cur.fetchall(), [(TENANT_ONE_ID, "one")])
            cur.execute("update public.conversation_state set revision = revision + 1 "
                        "where conversation_id = %s", (conv2,))
            self.assertEqual(cur.rowcount, 0, "cross-tenant UPDATE must touch nothing")
            cur.execute("update public.conversation_state set revision = revision + 1, "
                        "state = '{\"owner\": \"one\", \"v\": 2}' where conversation_id = %s",
                        (conv1,))
            self.assertEqual(cur.rowcount, 1)

    def test_backend_cannot_insert_for_another_tenant(self):
        with self.tx() as (cur, fx):
            _, conv2 = fx.conversation(TENANT_TWO_ID)
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            # Tenant two's id: refused by the policy's WITH CHECK.
            with self.raises(cur, errors.InsufficientPrivilege):
                fx.state(TENANT_TWO_ID, conv2)
            # Own tenant id on another tenant's conversation: refused by the composite FK.
            with self.raises(cur, errors.ForeignKeyViolation):
                fx.state(TENANT_ONE_ID, conv2)

    def test_backend_cannot_move_a_row_to_another_tenant(self):
        with self.tx() as (cur, fx):
            _, conv1 = fx.conversation(TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv1)
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            with self.raises(cur, errors.InsufficientPrivilege):
                cur.execute("update public.conversation_state set tenant_id = %s "
                            "where conversation_id = %s", (TENANT_TWO_ID, conv1))

    def test_backend_cannot_delete(self):
        with self.tx() as (cur, fx):
            _, conv1 = fx.conversation(TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv1)
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            with self.raises(cur, errors.InsufficientPrivilege):
                cur.execute("delete from public.conversation_state where conversation_id = %s",
                            (conv1,))

    def test_no_tenant_context_sees_and_writes_nothing(self):
        with self.tx() as (cur, fx):
            conv1, _ = self._two_tenants(cur, fx)
            self.act_as(cur, "app_backend", None)
            cur.execute("select count(*) from public.conversation_state")
            self.assertEqual(cur.fetchone()[0], 0)
            with self.raises(cur, errors.InsufficientPrivilege):
                fx.state(TENANT_ONE_ID, conv1)

    def test_backend_insert_in_own_tenant_works_and_is_unique_per_conversation(self):
        with self.tx() as (cur, fx):
            _, conv1 = fx.conversation(TENANT_ONE_ID)
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv1)
            cur.execute("select revision, state from public.conversation_state "
                        "where conversation_id = %s", (conv1,))
            self.assertEqual(cur.fetchone(), (0, {"items": []}))
            with self.raises(cur, errors.UniqueViolation):
                fx.state(TENANT_ONE_ID, conv1)


class ConversationStateConstraintTests(_DbCase):
    def test_state_must_be_an_object_within_64_kib_and_revision_non_negative(self):
        with self.tx() as (cur, fx):
            _, conv1 = fx.conversation(TENANT_ONE_ID)
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            for bad in ('[]', '"text"', '1', 'null'):
                with self.subTest(state=bad), self.raises(cur, errors.CheckViolation):
                    fx.state(TENANT_ONE_ID, conv1, bad)
            with self.raises(cur, errors.CheckViolation):
                fx.state(TENANT_ONE_ID, conv1, '{"x": "%s"}' % ("y" * 70_000))
            with self.raises(cur, errors.CheckViolation):
                cur.execute("insert into public.conversation_state "
                            "(tenant_id, conversation_id, revision) values (%s, %s, -1)",
                            (TENANT_ONE_ID, conv1))
            fx.state(TENANT_ONE_ID, conv1, '{"x": "%s"}' % ("y" * 60_000))


class ConversationStateCascadeTests(_DbCase):
    """Rows disappear only through the FK cascade, even though app_backend has no
    DELETE grant on the table (referential actions run as the table owner)."""

    def _count(self, cur, conv):
        cur.execute("select count(*) from public.conversation_state where conversation_id = %s",
                    (conv,))
        return cur.fetchone()[0]

    def test_deleting_the_conversation_removes_its_state(self):
        # Since 0046 (F46-2, Stage 2) only the privileged migration role deletes conversations.
        with self.tx() as (cur, fx):
            _, conv1 = fx.conversation(TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv1)
            self.assertEqual(self._count(cur, conv1), 1)
            cur.execute("delete from public.conversations where id = %s", (conv1,))
            self.assertEqual(self._count(cur, conv1), 0)

    def test_deleting_the_customer_removes_its_state(self):
        # The test suites' _cleanup deletes customers with the migration-level connection.
        with self.tx() as (cur, fx):
            customer, conv1 = fx.conversation(TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv1)
            cur.execute("delete from public.customers where id = %s", (customer,))
            self.assertEqual(cur.rowcount, 1)
            self.assertEqual(self._count(cur, conv1), 0)

    def test_backend_cannot_delete_the_conversation_or_the_customer(self):
        import psycopg
        with self.tx() as (cur, fx):
            customer, conv1 = fx.conversation(TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv1)
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            with self.raises(cur, psycopg.errors.InsufficientPrivilege):
                cur.execute("delete from public.conversations where id = %s", (conv1,))
            with self.raises(cur, psycopg.errors.InsufficientPrivilege):
                cur.execute("delete from public.customers where id = %s", (customer,))
            self.assertEqual(self._count(cur, conv1), 1)

    def test_other_conversations_keep_their_state(self):
        with self.tx() as (cur, fx):
            _, conv1 = fx.conversation(TENANT_ONE_ID)
            _, conv_b = fx.conversation(TENANT_ONE_ID)
            fx.state(TENANT_ONE_ID, conv1)
            fx.state(TENANT_ONE_ID, conv_b)
            cur.execute("delete from public.conversations where id = %s", (conv1,))
            self.assertEqual(self._count(cur, conv_b), 1)


class HandoverReasonTests(_DbCase):
    def _insert(self, cur, fx, reason):
        customer, conv = fx.conversation(TENANT_ONE_ID)
        key = uuid.uuid4().hex
        cur.execute(
            "insert into public.handover_requests (tenant_id, customer_id, conversation_id, "
            "wa_id, requested_product, product_key, reason, dedupe_key) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s)",
            (TENANT_ONE_ID, customer, conv, "254700" + key[:6], "Item", key, reason, key),
        )

    def test_all_six_reasons_are_accepted(self):
        with self.tx() as (cur, fx):
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            for reason in REASONS:
                with self.subTest(reason=reason):
                    self._insert(cur, fx, reason)

    def test_unknown_reason_is_still_refused(self):
        with self.tx() as (cur, fx):
            self.act_as(cur, "app_backend", TENANT_ONE_ID)
            with self.raises(cur, errors.CheckViolation):
                self._insert(cur, fx, "price_dispute")

    def test_constraint_is_validated_and_lists_six_0045_reasons_plus_0049_reason(self):
        # 0045 introduced exactly these six reasons. The suite runs on the full
        # migration chain, and 0049 adds exactly one more ('automation_unavailable',
        # the fallback-episode reason), and 0062 adds 'booking_request' (Bookings Phase 4a).
        # Pin all of them: the six from 0045 plus those two.
        with self.tx() as (cur, _):
            cur.execute("select convalidated, pg_get_constraintdef(oid) from pg_constraint "
                        "where conrelid = 'public.handover_requests'::regclass "
                        "and conname = 'handover_requests_reason_check'")
            validated, definition = cur.fetchone()
        self.assertTrue(validated)
        self.assertEqual(sorted(re.findall(r"'(\w+)'::text", definition)),
                         sorted(REASONS + ("automation_unavailable", "booking_request")))


if __name__ == "__main__":
    unittest.main()
