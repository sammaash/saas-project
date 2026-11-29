"""Phase 1, S4: Conversation State Manager.

Covers the manager's validation, revision/concurrency semantics, tenant isolation and
database-failure behaviour against ``public.conversation_state`` (migration 0045). Unit
tests run with no database; the database classes (``SaasDatabaseTestCase``) exercise the
real app_backend role and RLS and are skipped when no disposable test database is
configured.
"""

from __future__ import annotations

import os
import threading
import time
import unittest
import uuid
from decimal import Decimal
from unittest.mock import patch

import psycopg
from psycopg import errors as pg_errors

from saas import db_errors
from saas.conversation_state import (
    MAX_STATE_BYTES,
    ConversationStateError,
    ConversationStateManager,
    StateAlreadyExistsError,
    StateNotFoundError,
    StateUnavailableError,
    StateValidationError,
    StaleRevisionError,
    _seed_quotation_settings,
    validate_state,
)

try:
    from .saas_test_support import (
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )
except ImportError:  # pragma: no cover - discovery inside the tests directory
    from saas_test_support import (
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )


# =====================================================================================
# Unit tests (no database)
# =====================================================================================
class StateValidationTests(unittest.TestCase):
    def test_rejects_non_object_documents(self):
        for bad in ([1, 2], "text", 1, 1.5, True, None):
            with self.subTest(state=bad):
                with self.assertRaises(StateValidationError):
                    validate_state(bad)

    def test_accepts_and_copies_a_valid_object(self):
        document = {"items": [{"name": "Vanilla", "qty": 2}], "notes": None, "n": 0}
        result = validate_state(document)
        self.assertEqual(result, document)
        self.assertIsNot(result, document, "validate_state must return a copy")

    def test_rejects_non_serialisable_values(self):
        for bad in ({"x": Decimal("1")}, {"x": {1, 2, 3}}, {"x": object()}):
            with self.subTest(state=bad):
                with self.assertRaises(StateValidationError):
                    validate_state(bad)

    def test_rejects_nan_and_infinity(self):
        for bad in ({"x": float("nan")}, {"x": float("inf")}):
            with self.subTest(state=bad):
                with self.assertRaises(StateValidationError):
                    validate_state(bad)

    def test_size_limit_is_enforced(self):
        with self.assertRaises(StateValidationError):
            validate_state({"x": "y" * (MAX_STATE_BYTES + 1)})
        self.assertIn("x", validate_state({"x": "y" * 40_000}))

    def test_manager_rejects_invalid_state_before_any_sql(self):
        manager = ConversationStateManager("t-1", "c-1", database_url=None)
        for bad in ("text", [1, 2], {"x": {1, 2}}):
            with self.subTest(state=bad):
                with self.assertRaises(StateValidationError):
                    manager.create(bad)
        with self.assertRaises(StateValidationError):
            manager.update({"x": {1, 2}}, 0)

    def test_manager_rejects_an_invalid_revision_before_any_sql(self):
        manager = ConversationStateManager("t-1", "c-1", database_url=None)
        for bad in (-1, "zero", None, True, 0.5):
            with self.subTest(revision=bad):
                with self.assertRaises(StateValidationError):
                    manager.update({"x": 1}, bad)

    def test_manager_constructor_requires_tenant_and_conversation(self):
        with self.assertRaises(ValueError):
            ConversationStateManager("", "c-1")
        with self.assertRaises(ValueError):
            ConversationStateManager("  ", "c-1")
        with self.assertRaises(ConversationStateError):
            ConversationStateManager("t-1", "")


class StaleRevisionErrorTests(unittest.TestCase):
    def test_carries_expected_and_actual(self):
        error = StaleRevisionError(3, 7, "conv-9")
        self.assertEqual((error.expected, error.actual, error.conversation_id), (3, 7, "conv-9"))
        self.assertIn("revision 7", str(error))


class SeedQuotationSettingsTests(unittest.TestCase):
    def test_dict_seed_is_merged_without_mutating_the_source(self):
        source = {"a": 1}
        result = _seed_quotation_settings(source, {"enabled": True, "valid_days": 30})
        self.assertEqual(result["a"], 1)
        self.assertEqual(result["quotation_settings"], {"enabled": True, "valid_days": 30})
        self.assertNotIn("quotation_settings", source)

    def test_object_with_state_snapshot_is_supported(self):
        class Settings:
            def state_snapshot(self):
                return {"enabled": False, "valid_days": 14, "currency": "KES"}

        result = _seed_quotation_settings({}, Settings())
        self.assertEqual(result["quotation_settings"]["enabled"], False)

    def test_non_object_seed_is_rejected(self):
        with self.assertRaises(StateValidationError):
            _seed_quotation_settings({}, 42)


class _RaisingTxn:
    def __init__(self, error):
        self.error = error

    def __enter__(self):
        raise self.error

    def __exit__(self, *exc):
        return False


class DatabaseFailureTranslationTests(unittest.TestCase):
    def setUp(self):
        db_errors.reset()

    @staticmethod
    def _manager():
        return ConversationStateManager("t-1", "c-1", database_url=None)

    def _translates(self, error, stage):
        with patch(
            "saas.conversation_state.tenant_transaction",
            side_effect=lambda *a, **k: _RaisingTxn(error),
        ):
            with self.assertRaises(StateUnavailableError) as raised:
                if stage == "get":
                    self._manager().get()
                else:
                    self._manager().update({"x": 1}, 0)
            self.assertEqual(raised.exception.stage, stage)

    def test_connection_failure_becomes_state_unavailable(self):
        self._translates(psycopg.OperationalError("connection refused"), "get")

    def test_query_failure_becomes_state_unavailable(self):
        self._translates(pg_errors.QueryCanceled("statement timeout"), "get")

    def test_lock_timeout_becomes_state_unavailable_and_is_recorded(self):
        self._translates(pg_errors.LockNotAvailable("lock timeout"), "update")
        self.assertTrue(db_errors.lock_timeout_seen())

    def test_get_never_returns_none_for_an_outage(self):
        db_errors.reset()
        with patch(
            "saas.conversation_state.tenant_transaction",
            side_effect=lambda *a, **k: _RaisingTxn(psycopg.OperationalError("down")),
        ):
            with self.assertRaises(StateUnavailableError):
                self._manager().get()
        self.assertEqual(db_errors.unavailable_stage(), "get")


# =====================================================================================
# Database tests (real app_backend role and RLS)
# =====================================================================================
class _StateDbCase(SaasDatabaseTestCase):
    def setUp(self):
        db_errors.reset()
        self._customer_ids: list[str] = []

    def tearDown(self):
        self._cleanup()

    def _cleanup(self):
        if not self._customer_ids:
            return
        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                for customer_id in self._customer_ids:
                    cur.execute("delete from public.customers where id = %s", (customer_id,))
        finally:
            conn.close()
        self._customer_ids = []

    def _conversation(self, tenant_id):
        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "select id from public.tenant_channels where tenant_id = %s limit 1",
                    (tenant_id,),
                )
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
                return str(cur.fetchone()[0])
        finally:
            conn.close()
            self._customer_ids.append(customer_id)

    def _manager(self, tenant_id, conversation_id):
        return ConversationStateManager(
            tenant_id, conversation_id, database_url=app_backend_test_url()
        )


class ConversationStateDbTests(_StateDbCase):
    def test_create_and_get(self):
        conv = self._conversation(TENANT_ONE_ID)
        manager = self._manager(TENANT_ONE_ID, conv)
        created = manager.create({"items": [{"name": "Vanilla"}]})
        self.assertEqual(created.revision, 0)
        self.assertEqual(created.tenant_id, TENANT_ONE_ID)
        self.assertEqual(created.conversation_id, conv)
        fetched = manager.get()
        self.assertEqual(fetched.revision, 0)
        self.assertEqual(fetched.state, {"items": [{"name": "Vanilla"}]})

    def test_create_defaults_to_an_empty_object(self):
        conv = self._conversation(TENANT_ONE_ID)
        created = self._manager(TENANT_ONE_ID, conv).create()
        self.assertEqual(created.state, {})
        self.assertEqual(created.revision, 0)

    def test_create_twice_raises_already_exists(self):
        conv = self._conversation(TENANT_ONE_ID)
        manager = self._manager(TENANT_ONE_ID, conv)
        manager.create({"a": 1})
        with self.assertRaises(StateAlreadyExistsError):
            manager.create({"b": 2})

    def test_get_missing_returns_none(self):
        conv = self._conversation(TENANT_ONE_ID)
        self.assertIsNone(self._manager(TENANT_ONE_ID, conv).get())

    def test_get_or_create_creates_then_returns_the_same_record(self):
        conv = self._conversation(TENANT_ONE_ID)
        manager = self._manager(TENANT_ONE_ID, conv)
        first = manager.get_or_create({"a": 1})
        self.assertEqual(first.revision, 0)
        second = manager.get_or_create({"b": 2})
        self.assertEqual(second.revision, 0)
        self.assertEqual(second.state, {"a": 1}, "get_or_create must not overwrite")

    def test_update_increments_the_revision(self):
        conv = self._conversation(TENANT_ONE_ID)
        manager = self._manager(TENANT_ONE_ID, conv)
        created = manager.create({"a": 1})
        updated = manager.update({"a": 2}, created.revision)
        self.assertEqual(updated.revision, 1)
        self.assertEqual(updated.state, {"a": 2})
        self.assertEqual(manager.get().revision, 1)

    def test_update_with_a_stale_revision_is_rejected_and_writes_nothing(self):
        conv = self._conversation(TENANT_ONE_ID)
        manager = self._manager(TENANT_ONE_ID, conv)
        manager.create({"a": 1})
        manager.update({"a": 2}, 0)  # revision now 1
        with self.assertRaises(StaleRevisionError) as raised:
            manager.update({"a": 3}, 0)
        self.assertEqual((raised.exception.expected, raised.exception.actual), (0, 1))
        self.assertEqual(manager.get().state, {"a": 2}, "stale write must not land")

    def test_update_missing_raises_not_found(self):
        conv = self._conversation(TENANT_ONE_ID)
        with self.assertRaises(StateNotFoundError):
            self._manager(TENANT_ONE_ID, conv).update({"a": 1}, 0)


    def test_update_rejects_invalid_state_without_touching_the_database(self):
        conv = self._conversation(TENANT_ONE_ID)
        with self.assertRaises(StateValidationError):
            self._manager(TENANT_ONE_ID, conv).update([1, 2], 0)
        with self.assertRaises(StateValidationError):
            self._manager(TENANT_ONE_ID, conv).update({"x": "y" * (MAX_STATE_BYTES + 10)}, 0)

    def test_tenant_cannot_read_or_update_another_tenants_state(self):
        conv_b = self._conversation(TENANT_TWO_ID)
        self._manager(TENANT_TWO_ID, conv_b).create({"owner": "two"})

        foreign = self._manager(TENANT_ONE_ID, conv_b)
        self.assertIsNone(foreign.get())
        with self.assertRaises(StateNotFoundError):
            foreign.update({"owner": "hijacked"}, 0)
        self.assertEqual(self._manager(TENANT_TWO_ID, conv_b).get().state, {"owner": "two"})

    def test_concurrent_updates_do_not_silently_overwrite(self):
        conv = self._conversation(TENANT_ONE_ID)
        self._manager(TENANT_ONE_ID, conv).create({"n": 0})
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, int, str]] = []

        def worker(tag):
            manager = self._manager(TENANT_ONE_ID, conv)
            seen = manager.get()
            try:
                barrier.wait(15)
                updated = manager.update({"n": tag}, seen.revision)
                outcomes.append(("ok", tag, f"rev{updated.revision}"))
            except Exception as error:  # noqa: BLE001 - record which side lost the race
                outcomes.append((type(error).__name__, tag, ""))

        threads = [threading.Thread(target=worker, args=(tag,)) for tag in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        self.assertEqual(len(outcomes), 2, outcomes)
        oks = [o for o in outcomes if o[0] == "ok"]
        stale = [o for o in outcomes if o[0] == "StaleRevisionError"]
        self.assertEqual(len(oks), 1, outcomes)
        self.assertEqual(len(stale), 1, outcomes)
        self.assertEqual(self._manager(TENANT_ONE_ID, conv).get().revision, 1)

    def test_lock_timeout_raises_state_unavailable(self):
        conv = self._conversation(TENANT_ONE_ID)
        manager = self._manager(TENANT_ONE_ID, conv)
        manager.create({"x": 1})
        holder = _connect()
        try:
            with holder.cursor() as cur:
                cur.execute(
                    "select 1 from public.conversation_state "
                    "where tenant_id = %s and conversation_id = %s for update",
                    (TENANT_ONE_ID, conv),
                )
            started = time.monotonic()
            with patch.dict(os.environ, {db_errors.LOCK_TIMEOUT_ENV: "1"}):
                with self.assertRaises(StateUnavailableError) as raised:
                    manager.update({"x": 2}, 0)
            elapsed = time.monotonic() - started
        finally:
            holder.rollback()
            holder.close()
        self.assertLess(elapsed, 10.0)
        self.assertEqual(raised.exception.stage, "update")
        self.assertTrue(db_errors.lock_timeout_seen())

    def test_existing_conversation_without_state_stays_compatible(self):
        conv = self._conversation(TENANT_ONE_ID)
        manager = self._manager(TENANT_ONE_ID, conv)
        self.assertIsNone(manager.get(), "a missing record is 'no state', not an error")
        seeded = manager.get_or_create()
        self.assertEqual(seeded.revision, 0)
        self.assertEqual(seeded.state, {})


class ConversationStateSecurityTests(_StateDbCase):
    """Grants stay effective: backend-only access, no platform or dashboard role."""

    PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE")

    @staticmethod
    def _held(cursor, role, privilege):
        cursor.execute("select has_table_privilege(%s, 'public.conversation_state', %s)",
                       (role, privilege))
        return cursor.fetchone()[0]

    def test_app_backend_holds_select_insert_update_only(self):
        with self.superuser() as cur:
            self.assertTrue(self._held(cur, "app_backend", "SELECT"))
            self.assertTrue(self._held(cur, "app_backend", "INSERT"))
            self.assertTrue(self._held(cur, "app_backend", "UPDATE"))
            self.assertFalse(self._held(cur, "app_backend", "DELETE"))

    def test_platform_admin_and_dashboard_roles_hold_nothing(self):
        with self.superuser() as cur:
            for role in ("saas_platform_admin", "authenticated", "anon", "service_role"):
                cur.execute("select 1 from pg_roles where rolname = %s", (role,))
                if cur.fetchone() is None:
                    continue
                with self.subTest(role=role):
                    for privilege in self.PRIVS:
                        self.assertFalse(self._held(cur, role, privilege),
                                         f"{role} must not hold {privilege}")


if __name__ == "__main__":
    unittest.main()