"""Shared helpers for the Phase 1 SaaS isolation tests.

HOW IDENTITY IS SIMULATED
-------------------------
Each test connects as the PostgreSQL superuser (the role the migrations were applied as)
and then switches identity *inside a transaction*, exactly the way the platform does at
runtime:

    app_backend    SET LOCAL ROLE app_backend
                   select set_config('app.tenant_id', <uuid>, true)

    authenticated  SET LOCAL ROLE authenticated
                   select set_config('request.jwt.claims', '{"sub":"<user id>"}', true)

The second form is what Supabase's PostgREST does for a dashboard request: switch to the
`authenticated` role and expose the verified JWT claims. So these tests exercise the real
RLS path, not a simulation of it.

Two properties make this safe:

  * `SET LOCAL` is transaction-scoped, so no role or tenant context can leak between
    tests or (in production) between requests on a pooled connection.
  * Every helper rolls its transaction back, so the suite never mutates seeded data.

The suite skips without a database for local convenience. CI sets
SAAS_REQUIRE_TEST_DATABASE=1, which turns missing configuration into a failure. The test
DSN is read **only** from SAAS_TEST_DATABASE_URL: application/operator DSNs are never
fallbacks, and a Supabase, non-local or non-test-named target is rejected before connecting.
"""

from __future__ import annotations

import contextlib
import json
import os
import unittest
from typing import Any, Iterator
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit

# ---------------------------------------------------------------------------
# Deterministic seed identifiers -- kept in step with db/seeds/0001_dev_seed.sql.
# ---------------------------------------------------------------------------
TENANT_ONE_ID = "11111111-1111-4111-8111-111111111111"
TENANT_ONE_NAME = "Cindy Bakes"
TENANT_ONE_SLUG = "cindy-bakes"
TENANT_ONE_CHANNEL_ID = "c0000000-0000-4000-8000-000000000001"
TENANT_ONE_PHONE_NUMBER_ID = "dev-phone-id-cindy-001"
TENANT_ONE_OWNER_USER_ID = "aaaaaaaa-0000-4000-8000-000000000001"
TENANT_ONE_STAFF_USER_ID = "aaaaaaaa-0000-4000-8000-000000000002"

TENANT_TWO_ID = "22222222-2222-4222-8222-222222222222"
TENANT_TWO_NAME = "Test Bakery"
TENANT_TWO_SLUG = "test-bakery"
TENANT_TWO_CHANNEL_ID = "c0000000-0000-4000-8000-000000000002"
TENANT_TWO_PHONE_NUMBER_ID = "dev-phone-id-testbakery-002"
TENANT_TWO_OWNER_USER_ID = "bbbbbbbb-0000-4000-8000-000000000001"

OUTSIDER_USER_ID = "cccccccc-0000-4000-8000-000000000001"
INVITED_USER_ID = "cccccccc-0000-4000-8000-000000000002"
SECONDARY_OWNER_USER_ID = "aaaaaaaa-0000-4000-8000-000000000003"

PLAN_ID = "d0000000-0000-4000-8000-000000000001"
SUBSCRIPTION_ONE_ID = "e0000000-0000-4000-8000-000000000001"
SUBSCRIPTION_TWO_ID = "e0000000-0000-4000-8000-000000000002"

# Every Phase 1 tenant-scoped table, with the column that carries the tenant identity.
# `tenants` uses its primary key (the row IS the tenant); `plans` is platform-owned and
# therefore absent by design. Table-driven so that adding a table without updating the
# suite fails the structural test instead of silently escaping it.
TENANT_SCOPED_TABLES: tuple[tuple[str, str], ...] = (
    ("tenants", "id"),
    ("tenant_channels", "tenant_id"),
    ("tenant_users", "tenant_id"),
    ("tenant_settings", "tenant_id"),
    ("subscriptions", "tenant_id"),
    ("audit_log", "tenant_id"),
    ("products", "tenant_id"),
    ("product_variants", "tenant_id"),
    ("catalogue_import_batches", "tenant_id"),
    ("quotations", "tenant_id"),
    ("quotation_lines", "tenant_id"),
    ("quotation_briefs", "tenant_id"),
    ("quotation_deliveries", "tenant_id"),
    ("quotation_documents", "tenant_id"),
    ("whatsapp_webhook_events", "tenant_id"),
    ("whatsapp_conversations", "tenant_id"),
    ("orders", "tenant_id"),
    ("order_items", "tenant_id"),
    ("order_payments", "tenant_id"),
    ("customers", "tenant_id"),
    ("conversations", "tenant_id"),
    ("conversation_control_events", "tenant_id"),
    ("messages", "tenant_id"),
    ("handover_requests", "tenant_id"),
    # Migration 0045: server-owned conversation state (backend only, no DELETE grant).
    ("conversation_state", "tenant_id"),
    # Migration 0046: dispatch counter, allocation registry and reconciliation audit
    # (backend only; the audit is insert-only and immutable).
    ("conversation_dispatch", "tenant_id"),
    ("dispatch_allocations", "tenant_id"),
    ("dispatch_reconciliation_events", "tenant_id"),
    # Migration 0047: append-only staff/platform action audit (backend + provisioner only).
    ("handover_staff_actions", "tenant_id"),
    # Migration 0051: owner bulk-suppression preview tokens and batch audit (backend only;
    # append-only).
    ("dispatch_suppression_previews", "tenant_id"),
    ("dispatch_suppression_batches", "tenant_id"),
    # Migration 0052 (S6-11): J7 operational alerts. Platform-only: no grant to app_backend or
    # authenticated (access through SECURITY DEFINER functions); tenant_id is NULL for a
    # platform alert, so it is also listed in TABLES_WITH_NULLABLE_TENANT_ID.
    ("operational_alerts", "tenant_id"),
    # Migration 0053 (bot quality platform): versions, knowledge, evaluations (backend only;
    # no DELETE grant).
    ("bot_config_versions", "tenant_id"),
    ("knowledge_items", "tenant_id"),
    ("bot_evaluations", "tenant_id"),
    ("bot_evaluation_results", "tenant_id"),
    # 0053, AI Quality policy v1: optional critical rules per tenant (app_backend SELECT own rows
    # only; written by the platform definer function app.platform_set_bot_quality_rule).
    ("bot_quality_tenant_rules", "tenant_id"),
    ("tenant_order_sequences", "tenant_id"),
    # Migration 0040. The encrypted credential vault is tenant-owned, but it is the one
    # table NO application role may read directly -- see APP_BACKEND_INACCESSIBLE_TABLES.
    ("channel_credentials", "tenant_id"),
    # Migration 0054: Embedded Signup sessions (backend + provisioner; no DELETE grant).
    ("whatsapp_signup_sessions", "tenant_id"),
    # Migration 0055: message templates, their append-only history, and messaging consent
    # (backend only; no DELETE grant).
    ("whatsapp_templates", "tenant_id"),
    ("whatsapp_template_events", "tenant_id"),
    ("customer_messaging_consents", "tenant_id"),
    # Migration 0056: broadcasts, their frozen audience and append-only history
    # (backend only; no DELETE grant; the provisioner reads broadcasts through one
    # definer function).
    ("broadcasts", "tenant_id"),
    ("broadcast_recipients", "tenant_id"),
    ("broadcast_events", "tenant_id"),
    # Migration 0057: messaging automations (backend only; no DELETE grant; the provisioner
    # reads due work only through app.automation_due_tenants()).
    ("messaging_automations", "tenant_id"),
    ("quotation_followups", "tenant_id"),
    ("restock_subscriptions", "tenant_id"),
    ("automation_events", "tenant_id"),
    # Migration 0076: out-of-stock flow (backend only; no DELETE grant; the provisioner reads due
    # work only through app.stockout_due_tenants()). stockout_rollout is platform-owned (no tenant_id).
    ("stockout_settings", "tenant_id"),
    ("stockout_asks", "tenant_id"),
    ("stockout_notices", "tenant_id"),
    # Migration 0058: bookings core (backend only; booking_events is append-only). Since 0059
    # app_backend holds DELETE on exactly booking_service_staff and booking_time_off; every
    # other bookings table still has none.
    ("booking_services", "tenant_id"),
    ("booking_staff", "tenant_id"),
    ("booking_service_staff", "tenant_id"),
    ("booking_working_hours", "tenant_id"),
    ("booking_time_off", "tenant_id"),
    ("bookings", "tenant_id"),
    ("booking_events", "tenant_id"),
    # Migration 0060: booking messages work table (backend only; no DELETE grant; the
    # provisioner reads due work only through app.automation_due_tenants()).
    ("booking_reminders", "tenant_id"),
    ("booking_staff_digests", "tenant_id"),
    # Migration 0064: phone <-> BSUID aliases and the merge audit (backend only; no DELETE grant;
    # the audit is insert-only).
    ("customer_identity_aliases", "tenant_id"),
    ("customer_identity_merges", "tenant_id"),
    # Migration 0065: derived newest inbound/outbound message time per conversation (backend
    # only; no DELETE grant; written only by the deferred triggers on public.messages).
    ("conversation_message_marks", "tenant_id"),
    # Migration 0073: shared read state per conversation (backend only: select, insert, update; no
    # DELETE; removed with its conversation by the FK cascade).
    ("conversation_read_marks", "tenant_id"),
    # Migration 0078: phone push subscriptions and the one-notice-per-device delivery record (backend
    # only: select, insert, update, delete; a device goes with its member and its business).
    ("push_devices", "tenant_id"),
    ("push_deliveries", "tenant_id"),
    # Migration 0066: monthly usage events (backend only: select + insert, no UPDATE/DELETE).
    ("tenant_usage_events", "tenant_id"),
    # Migration 0071: extra AI replies granted by a Samma admin for one month (backend only: select +
    # insert, no UPDATE/DELETE, same grants as the 0066 usage table).
    ("tenant_usage_extras", "tenant_id"),
    # Migration 0067: current customer emoji reaction per message (backend only: select, insert,
    # delete, and update of three columns).
    ("message_reactions", "tenant_id"),
    # Migration 0068: lead qualification profile per customer (backend only: select, insert,
    # update; no DELETE; removed with its customer by the FK cascade).
    ("lead_profiles", "tenant_id"),
    # Migration 0070: per-channel WhatsApp chat-history import record (backend only: select, insert,
    # update; no DELETE; removed with its channel / tenant by the FK cascade).
    ("whatsapp_history_imports", "tenant_id"),
    # Migration 0070: staged history chunks waiting for the background importer (same grants).
    ("whatsapp_history_chunks", "tenant_id"),
    # Migration 0075: the Meta catalogue linked to a channel and per-variant sync results (backend only).
    ("whatsapp_catalogue_links", "tenant_id"),
    ("whatsapp_catalogue_items", "tenant_id"),
)

# Tables that the `authenticated` dashboard role holds no grant on at all, so a dashboard
# session cannot read or enumerate them (Postgres refuses the query outright, which is
# stronger than RLS filtering it to zero rows).
#
# Webhook processing, order/payment ledgers and customer message history are backend-only:
# migrations after 0030 grant to `app_backend` alone (see the privilege note at the top of
# 0032/0033), and the hardening test asserts no later migration re-grants to a
# Supabase-exposed role. The isolation suite must therefore skip these tables when it acts
# as a dashboard session instead of expecting zero rows.
AUTHENTICATED_INACCESSIBLE_TABLES = frozenset(
    {
        "whatsapp_webhook_events",
        "whatsapp_conversations",
        "orders",
        "order_items",
        "order_payments",
        "customers",
        "conversations",
        "messages",
        "tenant_order_sequences",
        "handover_requests",
        "quotation_briefs",
        "quotation_deliveries",
        # 0044: stored PDFs are served by the backend after its own membership check.
        "quotation_documents",
        # 0039 grants select/insert to app_backend only (staff inbox audit trail).
        "conversation_control_events",
        "channel_credentials",
        # 0045: app_backend only (post-0030 rule, DP-8).
        "conversation_state",
        # 0046: app_backend only.
        "conversation_dispatch",
        "dispatch_allocations",
        "dispatch_reconciliation_events",
        # 0047: app_backend (select/insert) and the provisioner only.
        "handover_staff_actions",
        # 0051: app_backend (select/insert) only.
        "dispatch_suppression_previews",
        "dispatch_suppression_batches",
        # 0052: no grant to any client or backend role (definer functions only).
        "operational_alerts",
        # 0053: app_backend only.
        "bot_config_versions",
        "knowledge_items",
        "bot_evaluations",
        "bot_evaluation_results",
        "bot_quality_tenant_rules",
        # 0054 / 0055: app_backend (and for signup sessions the provisioner) only.
        "whatsapp_signup_sessions",
        "whatsapp_templates",
        "whatsapp_template_events",
        "customer_messaging_consents",
        # 0056: app_backend (and SELECT on broadcasts for the provisioner) only.
        "broadcasts",
        "broadcast_recipients",
        "broadcast_events",
        # 0057: app_backend only.
        "messaging_automations",
        "quotation_followups",
        "restock_subscriptions",
        "automation_events",
        # 0076: app_backend only.
        "stockout_settings",
        "stockout_asks",
        "stockout_notices",
        # 0058: app_backend only.
        "booking_services",
        "booking_staff",
        "booking_service_staff",
        "booking_working_hours",
        "booking_time_off",
        "bookings",
        "booking_events",
        # 0060: app_backend only.
        "booking_reminders",
        "booking_staff_digests",
        # 0064: app_backend only.
        "customer_identity_aliases",
        "customer_identity_merges",
        # 0065: app_backend only.
        "conversation_message_marks",
        # 0073: app_backend only.
        "conversation_read_marks",
        # 0066: app_backend only.
        "tenant_usage_events",
        # 0071: app_backend only.
        "tenant_usage_extras",
        # 0067: app_backend only.
        "message_reactions",
        # 0068: app_backend only.
        "lead_profiles",
        # 0070: app_backend only.
        "whatsapp_history_imports",
        "whatsapp_history_chunks",
        # 0075: app_backend only.
        "whatsapp_catalogue_links",
        "whatsapp_catalogue_items",
        # 0078: app_backend only.
        "push_devices",
        "push_deliveries",
    }
)

# Tables that `app_backend` also holds no grant on. `public.channel_credentials` is the only
# member: the backend reads a credential exclusively through the SECURITY DEFINER accessor
# `app.channel_credential(uuid)`, so a direct query is refused outright (42501), which is
# stronger than RLS filtering it to zero rows; the isolation suite asserts the refusal.
APP_BACKEND_INACCESSIBLE_TABLES = frozenset({"channel_credentials", "operational_alerts"})

# Tables where FORCE ROW LEVEL SECURITY is deliberately NOT applied, because the
# SECURITY DEFINER helpers in migration 0010 read them. The tests separately prove that
# these tables are still filtered for application roles.
NOT_FORCED_BY_DESIGN = frozenset({"tenant_channels", "tenant_users"})

# Platform-owned tables: deliberately NOT tenant-scoped, so they must have no tenant_id.
PLATFORM_OWNED_TABLES = ("plans",)

# The one documented exception to tenant_id NOT NULL (requirement for audit_log): a
# platform-level event has no tenant, so its tenant_id is legitimately NULL. Every other
# tenant-owned table must be NOT NULL.
TABLES_WITH_NULLABLE_TENANT_ID = ("audit_log", "operational_alerts")  # 0052: NULL = platform alert

# ---------------------------------------------------------------------------
# Connections and identity switching
# ---------------------------------------------------------------------------
class TestDatabaseConfigurationError(RuntimeError):
    """The test database configuration is missing or unsafe to use."""


#: Any host containing one of these is a hosted Supabase endpoint, never a test database.
SUPABASE_HOST_MARKERS = ("supabase.co", "supabase.com", "pooler.supabase.com")
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
NON_DISPOSABLE_NAMES = frozenset({"postgres", "template0", "template1"})


def _is_loopback(host: str) -> bool:
    return host.lower() in LOOPBACK_HOSTS or host.startswith("/")


def _validate_test_database_url(url: str) -> str:
    """Refuse anything that is not an explicitly disposable local test database.

    The suite once fell back to ``SAAS_DATABASE_URL``; when that pointed at the production
    pooler, database tests tried to authenticate against production. This guard makes such a
    configuration an error instead of a silent connection attempt.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql"):
        raise TestDatabaseConfigurationError(
            "SAAS_TEST_DATABASE_URL must be a postgres:// or postgresql:// URL."
        )
    host = (parts.hostname or "").lower()
    if not host:
        raise TestDatabaseConfigurationError(
            "SAAS_TEST_DATABASE_URL must include an explicit host."
        )
    if any(marker in host for marker in SUPABASE_HOST_MARKERS):
        raise TestDatabaseConfigurationError(
            "Refusing a Supabase host as a test database; use a disposable local PostgreSQL."
        )
    username = (parts.username or "").lower()
    production_ref = (os.getenv("SAAS_PRODUCTION_PROJECT_REF") or "").strip().lower()
    if production_ref and production_ref in url.lower():
        raise TestDatabaseConfigurationError(
            "Refusing a URL that names the production project reference."
        )
    if "." in username and len(username.rsplit(".", 1)[1]) >= 16:
        raise TestDatabaseConfigurationError(
            "Refusing a pooled Supabase username as a test database login."
        )
    if not _is_loopback(host) and os.getenv("SAAS_TEST_DATABASE_ALLOW_REMOTE") != "1":
        raise TestDatabaseConfigurationError(
            "Refusing a non-local test database without SAAS_TEST_DATABASE_ALLOW_REMOTE=1."
        )
    database = (parts.path or "").lstrip("/")
    if not database:
        raise TestDatabaseConfigurationError(
            "SAAS_TEST_DATABASE_URL must name a database."
        )
    # libpq query parameters can silently override the visible host/database. A URL that
    # looks local but carries ?host=... or ?dbname=... is not a safe test target.
    query = parse_qs(parts.query, keep_blank_values=True)
    redirecting = {"host", "hostaddr", "port", "dbname", "service", "options", "user"}
    if redirecting.intersection(key.lower() for key in query):
        raise TestDatabaseConfigurationError(
            "Refusing a test URL whose query parameters can redirect the connection."
        )
    if database.lower() in NON_DISPOSABLE_NAMES:
        raise TestDatabaseConfigurationError(
            f"Refusing the shared '{database}' database as a test target."
        )
    confirmed = os.getenv("SAAS_TEST_DATABASE_CONFIRM") == database
    if "test" not in database.lower() and not confirmed:
        raise TestDatabaseConfigurationError(
            "The test database name must contain 'test' or exactly match "
            "SAAS_TEST_DATABASE_CONFIRM."
        )
    return url


def configured_test_database_url() -> str | None:
    """The explicitly configured disposable test database, or None.

    There is deliberately **no** fallback to SAAS_DATABASE_URL or
    SAAS_OPERATOR_DATABASE_URL: those are application/operator credentials and may point at
    production. An unsafe explicit value raises rather than being ignored.
    """
    explicit = os.getenv("SAAS_TEST_DATABASE_URL")
    if not explicit:
        return None
    return _validate_test_database_url(explicit)


def require_test_database_url() -> str:
    """The test database URL, or a clear failure. Used immediately before connecting."""
    url = configured_test_database_url()
    if not url:
        raise TestDatabaseConfigurationError(
            "SAAS_TEST_DATABASE_URL is required for database tests. Provision a disposable "
            "local PostgreSQL (for example a postgres:16 container), apply the migrations "
            "to it, and export SAAS_TEST_DATABASE_URL for that database only."
        )
    return url


def app_backend_test_url() -> str | None:
    """Test DSN for app_backend, never derived from a production-looking target.

    Prefer ``SAAS_TEST_APP_DATABASE_URL``. The local development password is used only
    for a loopback database; a remote test database must provide its own credential.
    """
    explicit = os.getenv("SAAS_TEST_APP_DATABASE_URL")
    base = configured_test_database_url()
    if explicit:
        _validate_test_database_url(explicit)
        if base:
            expected, actual = urlsplit(base), urlsplit(explicit)
            if (expected.hostname, expected.port, expected.path) != (
                actual.hostname,
                actual.port,
                actual.path,
            ):
                raise TestDatabaseConfigurationError(
                    "SAAS_TEST_APP_DATABASE_URL must target the same test database."
                )
        return explicit
    if not base:
        return None
    parts = urlsplit(base)
    host = parts.hostname or ""
    if not _is_loopback(host):
        raise TestDatabaseConfigurationError(
            "Set SAAS_TEST_APP_DATABASE_URL for a non-local test database; the development "
            "password is only allowed on loopback."
        )
    password = os.getenv("SAAS_TEST_APP_PASSWORD") or "dev_app_backend_password"
    hostname = f"[{host}]" if ":" in host else host
    netloc = f"app_backend:{quote(password, safe='')}@{hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def database_available() -> bool:
    return configured_test_database_url() is not None


def _connect(url: str | None = None) -> Any:
    try:
        import psycopg  # noqa: PLC0415  (optional dependency, imported lazily)
    except ModuleNotFoundError as error:  # pragma: no cover - developer feedback path
        raise RuntimeError(
            "psycopg is not installed. Run: pip install -r requirements.txt"
        ) from error
    return psycopg.connect(url or require_test_database_url())


@contextlib.contextmanager
def as_superuser(url: str | None = None) -> Iterator[Any]:
    """Migration-level connection. Bypasses RLS, so it is used only for catalog checks
    and for reading seed data -- never to prove isolation (that would prove nothing)."""
    conn = _connect(url)
    try:
        with conn.cursor() as cursor:
            yield cursor
    finally:
        # Always roll back: tests must never modify seeded rows.
        conn.rollback()
        conn.close()


@contextlib.contextmanager
def as_backend(tenant_id: str | None = None, url: str | None = None) -> Iterator[Any]:
    """Act as the Flask backend / bot: the app_backend role, optionally tenant-scoped.

    ``tenant_id=None`` is meaningful, not a default accident: it reproduces the
    "context missing" case, which must return no rows rather than all rows.
    """
    conn = _connect(url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("set local role app_backend")
            if tenant_id:
                # The same call the SaaS layer makes in saas/tenant_context.py.
                cursor.execute(
                    "select set_config('app.tenant_id', %s, true)", (str(tenant_id),)
                )
            yield cursor
    finally:
        conn.rollback()
        conn.close()


@contextlib.contextmanager
def as_user(user_id: str | None, url: str | None = None) -> Iterator[Any]:
    """Act as a dashboard session: authenticated role plus verified JWT claims.

    This mirrors PostgREST exactly -- switch to `authenticated`, expose the JWT claims --
    so policies depending on app.current_user_id() are exercised for real.
    """
    conn = _connect(url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("set local role authenticated")
            claims = json.dumps({"sub": str(user_id)}) if user_id else "{}"
            cursor.execute(
                "select set_config('request.jwt.claims', %s, true)", (claims,)
            )
            yield cursor
    finally:
        conn.rollback()
        conn.close()


def platform_admin_test_url() -> str | None:
    """Test DSN for saas_platform_admin, never derived from a production-looking target."""
    explicit = os.getenv("SAAS_TEST_PLATFORM_ADMIN_DATABASE_URL")
    base = configured_test_database_url()
    if explicit:
        _validate_test_database_url(explicit)
        if base:
            expected, actual = urlsplit(base), urlsplit(explicit)
            if (expected.hostname, expected.port, expected.path) != (
                actual.hostname,
                actual.port,
                actual.path,
            ):
                raise TestDatabaseConfigurationError(
                    "SAAS_TEST_PLATFORM_ADMIN_DATABASE_URL must target the test database."
                )
        return explicit
    if not base:
        return None
    parts = urlsplit(base)
    host = parts.hostname or ""
    if not _is_loopback(host):
        raise TestDatabaseConfigurationError(
            "Set SAAS_TEST_PLATFORM_ADMIN_DATABASE_URL for a non-local test database."
        )
    password = (
        os.getenv("SAAS_TEST_PLATFORM_ADMIN_PASSWORD") or "dev_platform_admin_password"
    )
    hostname = f"[{host}]" if ":" in host else host
    netloc = f"saas_platform_admin:{quote(password, safe='')}@{hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


PLATFORM_ADMIN_USER_ID = "f0000000-0000-4000-8000-000000000001"


def record_verified_account(cursor: Any, user_id: str) -> None:
    """Give ``user_id`` a platform directory entry inside an ``as_platform`` transaction.

    Migration 0043: tenant readiness only counts an owner whose account the platform
    verified through Supabase Auth (it has a ``platform_user_directory`` row). Tests that
    provision with a synthetic owner id record it here; the transaction is rolled back.
    """
    cursor.execute("reset role")
    cursor.execute(
        "insert into public.platform_user_directory (user_id, email) values (%s, %s) "
        "on conflict (user_id) do nothing",
        (user_id, f"verified-{str(user_id)[:8]}@example.test"),
    )
    cursor.execute("set local role saas_platform_admin")


@contextlib.contextmanager
def as_platform(
    user_id: str | None, register: bool = True, url: str | None = None
) -> Iterator[Any]:
    """Act as the platform API: saas_platform_admin plus verified JWT claims.

    ``register`` inserts the identity into platform_admins first (rolled back afterwards),
    so a test can prove both the allowed and the denied case.
    """
    conn = _connect(url)
    try:
        with conn.cursor() as cursor:
            if user_id and register:
                cursor.execute(
                    "insert into public.platform_admins (user_id) values (%s) "
                    "on conflict (user_id) do update set status = 'active'",
                    (user_id,),
                )
            cursor.execute("set local role saas_platform_admin")
            claims = json.dumps({"sub": str(user_id)}) if user_id else "{}"
            cursor.execute("select set_config('request.jwt.claims', %s, true)", (claims,))
            yield cursor
    finally:
        conn.rollback()
        conn.close()


# ---------------------------------------------------------------------------
# Base test case
# ---------------------------------------------------------------------------
class SaasDatabaseTestCase(unittest.TestCase):
    """Base class for Phase 1 database tests."""

    @classmethod
    def setUpClass(cls) -> None:
        url = configured_test_database_url()
        if not url:
            if os.getenv("SAAS_REQUIRE_TEST_DATABASE") == "1":
                raise AssertionError(
                    "SAAS_REQUIRE_TEST_DATABASE=1 but SAAS_TEST_DATABASE_URL is not "
                    "configured. Database tests never fall back to SAAS_DATABASE_URL."
                )
            raise unittest.SkipTest(
                "SAAS_TEST_DATABASE_URL is not configured; PostgreSQL isolation tests are "
                "skipped. Use a disposable local database, never an application DSN."
            )
        cls._assert_foundation_present()

    @classmethod
    def _assert_foundation_present(cls) -> None:
        """Fail with an actionable message when the database is up but not prepared."""
        try:
            with as_superuser() as cursor:
                cursor.execute("select to_regclass('public.tenants')")
                if cursor.fetchone()[0] is None:
                    raise AssertionError(
                        "public.tenants does not exist. Apply the Phase 1 migrations first:\n"
                        "    python db/run_migrations.py --include-local --seed"
                    )
                cursor.execute(
                    "select count(*) from public.tenants where id = %s", (TENANT_ONE_ID,)
                )
                if cursor.fetchone()[0] != 1:
                    raise AssertionError(
                        "Seed tenant 001 (Cindy Bakes) is missing. Load the development seed:\n"
                        "    python db/run_migrations.py --seed"
                    )
        except AssertionError:
            raise
        except Exception as error:  # pragma: no cover - connection failures
            raise AssertionError(
                f"Could not prepare the test database ({type(error).__name__}: {error}). "
                "Check SAAS_TEST_DATABASE_URL and that PostgreSQL is running."
            ) from error

    # -- convenience wrappers -------------------------------------------------
    def backend(self, tenant_id: str | None):
        """Backend/bot identity scoped to a tenant (None = no context at all)."""
        return as_backend(tenant_id)

    def user(self, user_id: str | None):
        """Dashboard identity with verified JWT claims."""
        return as_user(user_id)

    def superuser(self):
        """RLS-bypassing connection for catalog and fixture reads."""
        return as_superuser()

    @staticmethod
    def count_rows(cursor: Any, table: str, tenant_column: str, tenant_id: str) -> int:
        """Count rows for one tenant in a table.

        Table and column names come only from the module constants above (never from
        input), which is why interpolation is acceptable here.
        """
        cursor.execute(
            f"select count(*) from public.{table} where {tenant_column} = %s", (tenant_id,)
        )
        return cursor.fetchone()[0]
