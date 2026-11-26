"""S6-6, migration 0048 stage 6a: accept order, legacy resolution, event checks and indexes.

Proves MIGRATION_0048_SCOPE.md items 1-4 at the database level (v10 sections 6.2/6.4/7/8,
v11 sections 3/5):

* ``accept_seq``: sequence owned by the column, default on every insert, NULL for rows that
  existed before 0048 (L-pre), USAGE only for app_backend, nothing for the exposed roles;
* legacy resolution columns: domain and three-way pairing;
* checks ``leased_processing`` and ``accept_seq_required`` (added NOT VALID, then validated);
* claim and legacy partial indexes with the designed key order and predicates.

The gate, census and writer role (items 6-8) are covered by the Design E and AO-2 harnesses and
by test_migration_0038_pg17_nonsuperuser.py. The lease timing guard (item 5) and the commit
witness (item 11) arrive in stage 6b with their own tests.

Every database test runs in one transaction that is rolled back. Tests of a table constraint
disable the lease timing guard (stage 6b, item 5) inside that transaction, so they prove the
constraint itself; the guard's own rules are proven in test_s6_0048_lease_guard.py.
"""

from __future__ import annotations

import re
import unittest
import uuid
from pathlib import Path

try:
    from .saas_test_support import TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID
    from .test_s6_dispatch_schema import CHANNELS, _DbTest
except ImportError:  # pragma: no cover
    from saas_test_support import TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID  # type: ignore[no-redef]
    from test_s6_dispatch_schema import CHANNELS, _DbTest  # type: ignore[no-redef]

MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "0048_inbound_worker_cutover.sql"
SEQ = "public.whatsapp_webhook_events_accept_seq"


def _code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


class Migration0048FileTests(unittest.TestCase):
    def test_file_is_lf_only(self):
        # v15/v16 digest condition: body digests are taken from the exact bytes applied.
        self.assertNotIn(b"\r", MIGRATION.read_bytes())

    def test_sequence_privileges_are_explicit(self):
        code = _code(MIGRATION)
        self.assertIn(f"revoke all on sequence {SEQ}", code)
        self.assertIn(f"grant usage on sequence {SEQ} to app_backend;", code)
        self.assertNotIn("all sequences in schema", code.lower())

    def test_checks_are_added_not_valid_then_validated(self):
        code = _code(MIGRATION)
        for name in ("whatsapp_webhook_events_leased_processing", "whatsapp_webhook_events_accept_seq_required"):
            self.assertRegex(code, rf"add constraint {name}\s+check \([^;]*\) not valid;")
            self.assertIn(f"validate constraint {name};", code)


class _EventTest(_DbTest):
    def _insert(self, **cols):
        values = {"tenant_id": TENANT_ONE_ID, "channel_id": CHANNELS[TENANT_ONE_ID],
                  "message_id": "wamid.in." + uuid.uuid4().hex, "customer_key": "254700000000",
                  "status": "processing"}
        values.update(cols)
        names = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        return self.db.one(
            f"insert into public.whatsapp_webhook_events ({names}) values ({marks}) returning id, accept_seq",
            tuple(values.values()))

    def constraint_only(self):
        # Rolled back with the test transaction.
        self.db.run("alter table public.whatsapp_webhook_events"
                    " disable trigger whatsapp_webhook_events_lease_timing_guard")

    def assertConstraint(self, error, name):
        self.assertFails(error, "23514")
        self.assertEqual(getattr(error.diag, "constraint_name", None), name, str(error))


class AcceptSequenceTests(_EventTest):
    def test_every_new_insert_receives_an_increasing_accept_seq(self):
        _, first = self._insert()
        _, second = self._insert()
        self.assertIsNotNone(first)
        self.assertGreater(second, first)

    def test_sequence_is_owned_by_the_column(self):
        self.assertEqual(self.db.one(
            "select pg_get_serial_sequence('public.whatsapp_webhook_events', 'accept_seq')")[0], SEQ)

    def test_sequence_owner_is_the_table_owner(self):
        # Needed for OWNED BY, and so a superuser runner (path P) does not leave a superuser-owned
        # sequence behind (Design E E03/E04/E10, stage 6a finding).
        self.assertEqual(*self.db.one(
            "select (select relowner from pg_class where oid = %s::regclass),"
            " (select relowner from pg_class where oid = 'public.whatsapp_webhook_events'::regclass)", (SEQ,)))

    def test_app_backend_has_usage_only(self):
        for privilege, expected in (("USAGE", True), ("SELECT", False), ("UPDATE", False)):
            self.assertEqual(self.db.one(
                "select has_sequence_privilege('app_backend', %s, %s)", (SEQ, privilege))[0], expected, privilege)

    def test_exposed_roles_have_nothing(self):
        for role in ("anon", "authenticated", "service_role", "saas_platform_admin"):
            if not self.db.one("select exists (select 1 from pg_roles where rolname = %s)", (role,))[0]:
                continue
            self.assertFalse(self.db.one(
                "select has_sequence_privilege(%s, %s, 'USAGE,SELECT,UPDATE')", (role, SEQ))[0], role)

    def test_app_backend_insert_draws_the_sequence(self):
        self.db.as_backend(TENANT_ONE_ID)
        row = self.db.one(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key) "
            "values (%s, %s, %s, '254700000001') returning accept_seq",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex))
        self.assertIsNotNone(row[0])


class LegacyResolutionTests(_EventTest):
    def test_domain(self):
        self.constraint_only()
        event, _ = self._insert(status="processed")
        self.assertConstraint(self.db.fails(
            "update public.whatsapp_webhook_events set legacy_resolution = 'other', legacy_resolved_at = now(),"
            " legacy_resolved_by = %s where id = %s", (TENANT_ONE_OWNER_USER_ID, event)),
            "whatsapp_webhook_events_legacy_resolution_domain")

    def test_pairing_rejects_every_partial_combination(self):
        self.constraint_only()
        event, _ = self._insert(status="processed")
        partial = (
            ("'handled_by_staff'", "null", "null"),
            ("'handled_by_staff'", "now()", "null"),
            ("'handled_by_staff'", "null", "%(u)s"),
            ("null", "now()", "%(u)s"),
            ("null", "now()", "null"),
            ("null", "null", "%(u)s"),
        )
        for resolution, at, by in partial:
            sql = (f"update public.whatsapp_webhook_events set legacy_resolution = {resolution},"
                   f" legacy_resolved_at = {at}, legacy_resolved_by = {by} where id = %(e)s")
            self.assertConstraint(self.db.fails(sql, {"u": TENANT_ONE_OWNER_USER_ID, "e": event}),
                                  "whatsapp_webhook_events_legacy_resolution_pair")

    def test_complete_resolution_is_accepted(self):
        self.constraint_only()
        event, _ = self._insert(status="processed")
        self.assertSucceeds(self.db.fails(
            "update public.whatsapp_webhook_events set legacy_resolution = 'handled_by_staff',"
            " legacy_resolved_at = now(), legacy_resolved_by = %s where id = %s",
            (TENANT_ONE_OWNER_USER_ID, event)))


class EventCheckTests(_EventTest):
    def test_leased_processing_requires_a_token_for_new_path_rows(self):
        self.constraint_only()
        self.assertConstraint(self.db.fails(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key,"
            " status, lease_generation) values (%s, %s, %s, '254700000000', 'processing', 1)",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex)),
            "whatsapp_webhook_events_leased_processing")

    def test_legacy_row_without_token_is_valid(self):
        event, seq = self._insert()
        self.assertEqual(self.db.one(
            "select lease_generation, lease_token from public.whatsapp_webhook_events where id = %s",
            (event,)), (0, None))
        self.assertIsNotNone(seq)

    def test_accept_seq_required_for_new_path_rows(self):
        self.constraint_only()
        self.assertConstraint(self.db.fails(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key,"
            " status, lease_token, lease_generation, lease_expires_at, accept_seq)"
            " values (%s, %s, %s, '254700000000', 'processing', gen_random_uuid(), 1, clock_timestamp(), null)",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex)),
            "whatsapp_webhook_events_accept_seq_required")

    def test_l_pre_row_may_keep_a_null_accept_seq(self):
        event, _ = self._insert(accept_seq=None)
        self.assertIsNone(self.db.one(
            "select accept_seq from public.whatsapp_webhook_events where id = %s", (event,))[0])

    def test_requeued_row_may_have_a_null_accept_seq(self):
        # Shape of a v11 U3 requeue (L-pre: accept_seq NULL). The transition rule (U3) is proven in
        # test_s6_0048_lease_guard.py.
        self.constraint_only()
        self.assertSucceeds(self.db.fails(
            "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key,"
            " status, lease_token, lease_generation, lease_expires_at, accept_seq,"
            " legacy_resolution, legacy_resolved_at, legacy_resolved_by)"
            " values (%s, %s, %s, '254700000000', 'processing', gen_random_uuid(), 1, clock_timestamp(), null,"
            " 'requeued', now(), %s)",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex, TENANT_ONE_OWNER_USER_ID)))

    def test_checks_are_validated(self):
        rows = dict(self.db.cur.execute(
            "select conname, convalidated from pg_constraint where conrelid = 'public.whatsapp_webhook_events'::regclass"
            " and conname in ('whatsapp_webhook_events_leased_processing',"
            " 'whatsapp_webhook_events_accept_seq_required', 'whatsapp_webhook_events_legacy_resolution_domain',"
            " 'whatsapp_webhook_events_legacy_resolution_pair')").fetchall())
        self.assertEqual(rows, {
            "whatsapp_webhook_events_leased_processing": True,
            "whatsapp_webhook_events_accept_seq_required": True,
            "whatsapp_webhook_events_legacy_resolution_domain": True,
            "whatsapp_webhook_events_legacy_resolution_pair": True,
        })


class IndexTests(_EventTest):
    EXPECTED = {
        "whatsapp_webhook_events_claim_idx":
            "CREATE INDEX whatsapp_webhook_events_claim_idx ON public.whatsapp_webhook_events USING btree"
            " (tenant_id, channel_id, customer_key, accept_seq NULLS FIRST, received_at, id)"
            " WHERE ((status = 'processing'::text) AND (lease_generation > 0))",
        "whatsapp_webhook_events_legacy_idx":
            "CREATE INDEX whatsapp_webhook_events_legacy_idx ON public.whatsapp_webhook_events USING btree"
            " (tenant_id, channel_id, customer_key, received_at)"
            " WHERE ((status = 'processing'::text) AND (lease_generation = 0))",
    }

    def test_claim_and_legacy_indexes_are_exactly_as_designed(self):
        for name, definition in self.EXPECTED.items():
            self.assertEqual(self.db.one(
                "select pg_get_indexdef(%s::regclass)", (f"public.{name}",))[0], definition)


if __name__ == "__main__":
    unittest.main()
