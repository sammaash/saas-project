"""Phase 1, S4: tenant-specific quotation settings and their state integration.

Unit tests exercise the pure resolver; the database tests prove tenant-scoped retrieval,
isolation between tenants and the snapshot written into conversation state. Database
classes are skipped when no disposable test database is configured.
"""

from __future__ import annotations

from decimal import Decimal
import unittest

from saas import quotations as saas_quotations
from saas.quotation_settings import (
    DEFAULT_VALID_DAYS,
    load_quotation_settings,
    resolve_settings,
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
# Unit tests (pure resolver, no database)
# =====================================================================================
class QuotationSettingsResolutionTests(unittest.TestCase):
    def _resolve(self, configuration, currency="KES"):
        return resolve_settings(TENANT_ONE_ID, {"configuration": configuration, "currency": currency})

    def test_enabled_requires_the_explicit_opt_in(self):
        self.assertTrue(self._resolve({"quotations": {"enabled": True}}).enabled)
        for bad in (
            {"quotations": {"enabled": False}},
            {"quotations": {}},
            {"quotations": "yes"},
            {"quotations": None},
            {},
        ):
            with self.subTest(configuration=bad):
                self.assertFalse(self._resolve(bad).enabled)

    def test_enabled_delegates_to_the_existing_detector(self):
        configuration = {"quotations": {"enabled": True}}
        self.assertEqual(
            self._resolve(configuration).enabled,
            saas_quotations.quotations_enabled(configuration),
        )

    def test_valid_days_falls_back_safely(self):
        cases = {None: 14, "": 14, "abc": 14, 0: 14, -5: 14, 366: 14, 90: 90, "30": 30, 1: 1, 365: 365}
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self._resolve({"quotation_valid_days": value}).valid_days, expected)

    def test_tax_rate_is_validated(self):
        cases = {None: None, "": None, "abc": None, -1: None, 101: None, 0: Decimal("0"),
                 16: Decimal("16"), "16.5": Decimal("16.5"), 100: Decimal("100")}
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self._resolve({"tax_rate": value}).tax_rate, expected)

    def test_terms_are_cleaned_and_capped(self):
        self.assertIsNone(self._resolve({}).terms)
        self.assertIsNone(self._resolve({"quotation_terms": "  "}).terms)
        self.assertEqual(self._resolve({"quotation_terms": "Pay 50% now"}).terms, "Pay 50% now")
        self.assertEqual(
            len(self._resolve({"quotation_terms": "x" * 10_000}).terms), 4_000
        )

    def test_currency_and_missing_row_fail_closed(self):
        settings = resolve_settings(TENANT_ONE_ID, None)
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.valid_days, DEFAULT_VALID_DAYS)
        self.assertIsNone(settings.tax_rate)
        self.assertIsNone(settings.terms)
        self.assertEqual(settings.currency, "KES")

    def test_non_object_configuration_fails_closed(self):
        settings = resolve_settings(TENANT_ONE_ID, {"configuration": "not-a-dict", "currency": "USD"})
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.currency, "USD")

    def test_state_snapshot_is_small_and_informational(self):
        settings = resolve_settings(
            TENANT_ONE_ID,
            {"configuration": {"quotations": {"enabled": True}, "quotation_valid_days": 30},
             "currency": "KES"},
        )
        self.assertEqual(
            settings.state_snapshot(),
            {"enabled": True, "valid_days": 30, "currency": "KES"},
        )
        self.assertNotIn("tax_rate", settings.state_snapshot())


# =====================================================================================
# Database tests (real app_backend role and RLS)
# =====================================================================================
class _QuotationDbCase(SaasDatabaseTestCase):
    def setUp(self):
        self._saved_configuration: dict[str, object] = {}
        self._customer_ids: list[str] = []

    def tearDown(self):
        self._restore_configuration()
        self._cleanup_conversations()

    def _snapshot_configuration(self, tenant_id):
        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "select configuration from public.tenant_settings where tenant_id = %s",
                    (tenant_id,),
                )
                self._saved_configuration[tenant_id] = cur.fetchone()[0]
        finally:
            conn.close()

    def _set_configuration(self, tenant_id, configuration):
        from psycopg.types.json import Jsonb  # noqa: PLC0415 - test-local

        if tenant_id not in self._saved_configuration:
            self._snapshot_configuration(tenant_id)
        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "update public.tenant_settings set configuration = %s where tenant_id = %s",
                    (Jsonb(configuration), tenant_id),
                )
        finally:
            conn.close()

    def _restore_configuration(self):
        from psycopg.types.json import Jsonb  # noqa: PLC0415 - test-local

        if not self._saved_configuration:
            return
        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                for tenant_id, configuration in self._saved_configuration.items():
                    cur.execute(
                        "update public.tenant_settings set configuration = %s where tenant_id = %s",
                        (Jsonb(configuration), tenant_id),
                    )
        finally:
            conn.close()
        self._saved_configuration = {}

    def _conversation(self, tenant_id):
        import uuid  # noqa: PLC0415 - test-local helper

        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "select id from public.tenant_channels where tenant_id = %s limit 1",
                    (tenant_id,),
                )
                channel_id = cur.fetchone()[0]
                cur.execute(
                    "insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                    (tenant_id, "2547" + uuid.uuid4().hex[:8]),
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

    def _cleanup_conversations(self):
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


class QuotationSettingsDbTests(_QuotationDbCase):
    def test_retrieval_is_tenant_scoped_and_isolated(self):
        self._set_configuration(
            TENANT_ONE_ID,
            {"quotations": {"enabled": True}, "quotation_valid_days": 30, "tax_rate": 16},
        )
        a = load_quotation_settings(TENANT_ONE_ID, app_backend_test_url())
        b = load_quotation_settings(TENANT_TWO_ID, app_backend_test_url())

        self.assertTrue(a.enabled)
        self.assertEqual(a.valid_days, 30)
        self.assertEqual(a.tax_rate, Decimal("16"))

        # Tenant B is unaffected by tenant A's settings.
        self.assertFalse(b.enabled)
        self.assertEqual(b.valid_days, 14)
        self.assertIsNone(b.tax_rate)

    def test_disabled_is_the_safe_default_when_unconfigured(self):
        settings = load_quotation_settings(TENANT_TWO_ID, app_backend_test_url())
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.valid_days, 14)
        self.assertIsNone(settings.tax_rate)

    def test_missing_and_invalid_settings_stay_disabled_or_safe(self):
        self._set_configuration(TENANT_ONE_ID, {"quotations": {"enabled": False}})
        self.assertFalse(load_quotation_settings(TENANT_ONE_ID, app_backend_test_url()).enabled)

        self._set_configuration(
            TENANT_ONE_ID,
            {"quotations": {"enabled": True}, "tax_rate": "not-a-number", "quotation_valid_days": 999},
        )
        settings = load_quotation_settings(TENANT_ONE_ID, app_backend_test_url())
        self.assertTrue(settings.enabled, "the enabled flag is read independently")
        self.assertEqual(settings.valid_days, 14, "invalid validity falls back")
        self.assertIsNone(settings.tax_rate, "invalid tax rate means no tax is computed")

    def test_settings_integrate_with_state_initialisation_and_retrieval(self):
        from saas.conversation_state import (
            ConversationStateManager,
            QUOTATION_SETTINGS_KEY,
        )

        self._set_configuration(
            TENANT_ONE_ID,
            {"quotations": {"enabled": True}, "quotation_valid_days": 30, "tax_rate": 16},
        )
        settings = load_quotation_settings(TENANT_ONE_ID, app_backend_test_url())

        conv_a = self._conversation(TENANT_ONE_ID)
        manager_a = ConversationStateManager(TENANT_ONE_ID, conv_a, database_url=app_backend_test_url())
        manager_a.create(quotation_settings=settings)

        stored = manager_a.get().state
        self.assertEqual(stored[QUOTATION_SETTINGS_KEY], settings.state_snapshot())
        self.assertTrue(stored[QUOTATION_SETTINGS_KEY]["enabled"])

        # A second tenant's state carries its own (disabled) snapshot, never A's.
        default_b = load_quotation_settings(TENANT_TWO_ID, app_backend_test_url())
        conv_b = self._conversation(TENANT_TWO_ID)
        manager_b = ConversationStateManager(TENANT_TWO_ID, conv_b, database_url=app_backend_test_url())
        manager_b.create(quotation_settings=default_b)
        stored_b = manager_b.get().state
        self.assertFalse(stored_b[QUOTATION_SETTINGS_KEY]["enabled"])
        self.assertNotEqual(
            stored_b[QUOTATION_SETTINGS_KEY], stored[QUOTATION_SETTINGS_KEY],
            "one tenant's snapshot must not leak into another tenant's state",
        )

    def test_stored_snapshot_is_not_the_authoritative_source(self):
        from saas.conversation_state import ConversationStateManager, QUOTATION_SETTINGS_KEY

        self._set_configuration(TENANT_ONE_ID, {"quotations": {"enabled": True}})
        conv = self._conversation(TENANT_ONE_ID)
        manager = ConversationStateManager(TENANT_ONE_ID, conv, database_url=app_backend_test_url())
        manager.create(
            quotation_settings=load_quotation_settings(TENANT_ONE_ID, app_backend_test_url())
        )

        # The tenant later disables quotations; the authoritative read reflects that,
        # even though the conversation's old snapshot still says enabled.
        self._set_configuration(TENANT_ONE_ID, {"quotations": {"enabled": False}})
        self.assertFalse(load_quotation_settings(TENANT_ONE_ID, app_backend_test_url()).enabled)
        self.assertTrue(
            manager.get().state[QUOTATION_SETTINGS_KEY]["enabled"],
            "the snapshot is a historical convenience, not the live truth",
        )


if __name__ == "__main__":
    unittest.main()