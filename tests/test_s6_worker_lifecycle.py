"""S6-1 worker skeleton lifecycle tests.

Unit tests (no database) exercise configuration parsing/validation, the loop's schedule/
back-off/circuit-breaker, graceful shutdown, signal handlers, and logging hygiene. Database
tests exercise the real ``app_backend`` path: role enforcement, ``active_dispatch_tenants()``,
per-tenant context and cross-tenant isolation (TI-2 / TI-5). Database tests skip unless
``SAAS_TEST_DATABASE_URL`` is configured.
"""

from __future__ import annotations

import logging
import os
import pathlib
import signal
import threading
import unittest
from unittest import mock

from platform_admin.config import ConfigError
from platform_admin.worker import __main__ as worker_main
from platform_admin.worker import config as worker_config
from platform_admin.worker import loop as worker_loop
from platform_admin.worker.config import WorkerConfig, default_worker_id
from platform_admin.worker.loop import DatabaseBackoff, TenantCircuitBreaker, WorkerLoop

try:
    from .saas_test_support import (
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        app_backend_test_url,
        as_superuser,
    )
except ImportError:  # pragma: no cover - non-package test-run fallback
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        app_backend_test_url,
        as_superuser,
    )

_WORKER_DIR = pathlib.Path(worker_loop.__file__).resolve().parent


def _env(**overrides: str) -> dict[str, str]:
    base = {
        "SAAS_DATABASE_URL": "postgresql://app_backend:secret@127.0.0.1:5432/postgres",
        "SAAS_ENVIRONMENT": "development",
    }
    base.update(overrides)
    return base


# Synthetic identities for the worker environment-isolation tests (S6-1.1).
_PROD_REF = "abcdefghijklmnopqrst"  # 20-char Supabase project reference
_STAGING_HOST = "staging-db.internal"
_PROD_HOST = "prod-db.internal"


# ---------------------------------------------------------------------------
# Fakes for unit tests that exercise the loop without a database
# ---------------------------------------------------------------------------
class _FakeCursor:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def execute(self, sql, params=()):  # noqa: ARG002 - shape only
        return None

    def fetchall(self):
        return [tuple(r) for r in self.rows]

    def fetchone(self):
        return tuple(self.rows[0]) if self.rows else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConnection:
    def __init__(self, rows=()):
        self.rows = rows
        self.closed = False

    def cursor(self):
        return _FakeCursor(self.rows)

    def close(self):
        self.closed = True

    def rollback(self):
        pass

    def commit(self):
        pass


# ---------------------------------------------------------------------------
# 1. Configuration
# ---------------------------------------------------------------------------
class WorkerConfigTests(unittest.TestCase):
    def test_missing_database_url_fails_closed(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env({"SAAS_DATABASE_URL": ""})

    def test_forbidden_db_login_is_refused(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(_env(SAAS_DATABASE_URL="postgresql://postgres:secret@host/db"))
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(_env(SAAS_DATABASE_URL="postgresql://service_role.abcdefghijklmnop:x@host/db"))

    def test_invalid_integer_fails_closed(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(_env(S6_POLL_INTERVAL_S="nope"))
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(_env(S6_LEASE_S="0"))

    def test_unknown_job_fails_closed(self):
        # S6-1 implements no jobs, so any configured job is refused.
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(_env(S6_WORKER_JOBS="j1_inbound"))

    def test_invalid_environment_fails_closed(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(_env(SAAS_ENVIRONMENT="dev"))

    def test_defaults_are_applied(self):
        cfg = WorkerConfig.from_env(_env())
        self.assertEqual(cfg.poll_interval_s, 2)
        self.assertEqual(cfg.lease_s, 60)
        self.assertEqual(cfg.max_attempts, 5)
        self.assertEqual(cfg.worker_jobs, ())
        self.assertEqual(cfg.environment, "development")  # explicit, no silent default

    def test_repr_never_leaks_the_dsn(self):
        cfg = WorkerConfig(
            database_url="postgresql://app_backend:secret-password@host/db", environment="production"
        )
        self.assertNotIn("secret-password", repr(cfg))
        self.assertNotIn("postgresql://", repr(cfg))


# ---------------------------------------------------------------------------
# 2. Back-off and circuit breaker
# ---------------------------------------------------------------------------
class DatabaseBackoffTests(unittest.TestCase):
    def test_grows_to_ceiling_and_resets(self):
        backoff = DatabaseBackoff(initial_s=2.0, maximum_s=60.0, factor=2.0)
        waits = [backoff.failure() for _ in range(10)]
        self.assertEqual(waits[0], 2.0)
        self.assertEqual(waits[1], 4.0)
        self.assertLessEqual(backoff.current(), 60.0)
        backoff.success()
        self.assertEqual(backoff.current(), 2.0)

    def test_recovery_resets_on_success(self):
        backoff = DatabaseBackoff(initial_s=2.0, maximum_s=60.0)
        backoff.failure()
        backoff.failure()
        self.assertGreater(backoff.current(), 2.0)
        backoff.success()
        self.assertEqual(backoff.current(), 2.0)


class TenantCircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self._now = [0.0]
        self.breaker = TenantCircuitBreaker(threshold=3, cool_down_s=30.0, now=lambda: self._now[0])

    def test_opens_after_threshold_failures(self):
        for _ in range(3):
            self.assertFalse(self.breaker.is_open("A"))
            self.breaker.record_failure("A")
        self.assertTrue(self.breaker.is_open("A"))

    def test_one_tenants_failure_does_not_affect_another(self):
        for _ in range(3):
            self.breaker.record_failure("A")
        self.assertTrue(self.breaker.is_open("A"))
        self.assertFalse(self.breaker.is_open("B"))  # TI-2: tenant B unaffected

    def test_half_open_after_cool_down(self):
        for _ in range(3):
            self.breaker.record_failure("A")
        self.assertTrue(self.breaker.is_open("A"))
        self._now[0] = 31.0
        self.assertTrue(self.breaker.allows("A"))  # a single trial is allowed after cool-down

    def test_success_closes(self):
        for _ in range(3):
            self.breaker.record_failure("A")
        self.breaker.record_success("A")
        self.assertFalse(self.breaker.is_open("A"))


# ---------------------------------------------------------------------------
# 3. Loop (scheduler, back-off, circuit breaker, heartbeat, shutdown)
# ---------------------------------------------------------------------------
class WorkerLoopTests(unittest.TestCase):
    def _config(self, **kwargs):
        base = dict(
            database_url="postgresql://app_backend:x@host/db",
            environment="development",
            poll_interval_s=2,
            tenant_batch=10,
        )
        base.update(kwargs)
        return WorkerConfig(**base)

    def _loop(self, config=None, connect=None, stop_event=None):
        return WorkerLoop(
            config or self._config(),
            connect=connect,
            stop_event=stop_event,
            sleep=lambda s: None,
            jitter=lambda: 0.0,
        )

    def test_run_once_heartbeats_and_closes_connection(self):
        conn = _FakeConnection(rows=[(TENANT_ONE_ID,), (TENANT_TWO_ID,)])
        loop = self._loop(connect=lambda url: conn)
        with mock.patch.object(loop, "_run_tenant", return_value=TENANT_ONE_ID) as run_tenant:
            result = loop.run_once()
        self.assertTrue(result.ok)
        self.assertEqual(result.tenants_seen, 2)
        self.assertEqual(result.tenants_run, 2)
        self.assertEqual(run_tenant.call_count, 2)
        self.assertTrue(conn.closed)  # no leaked connection

    def test_run_once_db_unavailable_backs_off(self):
        import psycopg

        def connect(url):
            raise psycopg.OperationalError("connection refused")

        loop = self._loop(connect=connect)
        result = loop.run_once()
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "DB_UNAVAILABLE")
        self.assertEqual(loop._backoff.current(), 4.0)

    def test_run_once_recovers_after_transient_failure(self):
        import psycopg

        state = {"down": True}

        def connect(url):
            if state["down"]:
                raise psycopg.OperationalError("down")
            return _FakeConnection(rows=[])

        loop = self._loop(connect=connect)
        self.assertEqual(loop.run_once().code, "DB_UNAVAILABLE")
        state["down"] = False
        with mock.patch.object(loop, "_run_tenant", return_value=None):
            second = loop.run_once()
        self.assertTrue(second.ok)
        self.assertEqual(loop._backoff.current(), 2.0)  # reset after success

    def test_non_db_exception_is_classified_not_fatal(self):
        loop = self._loop(connect=lambda url: _FakeConnection(rows=[]))
        with mock.patch.object(loop, "_active_tenants", side_effect=RuntimeError("boom")):
            result = loop.run_once()
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "ERROR")

    def test_circuit_breaker_isolates_a_failing_tenant(self):
        # TI-2: tenant A's fault opens only A's breaker; tenant B keeps running.
        import psycopg

        tenants = [TENANT_ONE_ID, TENANT_TWO_ID]
        loop = self._loop(connect=lambda url: _FakeConnection(rows=[(t,) for t in tenants]))

        def flaky_tenant(tid):
            if tid == TENANT_ONE_ID:
                raise psycopg.OperationalError("tenant A db down")
            return tid

        with mock.patch.object(loop, "_run_tenant", side_effect=flaky_tenant):
            for _ in range(3):
                loop.run_once()
        self.assertTrue(loop._breakers.is_open(TENANT_ONE_ID))
        self.assertFalse(loop._breakers.is_open(TENANT_TWO_ID))

        # On a healthy cycle A is skipped and B still runs.
        with mock.patch.object(loop, "_run_tenant", return_value=TENANT_TWO_ID):
            result = loop.run_once()
        self.assertEqual(result.tenants_run, 1)

    def test_request_shutdown_stops_the_loop(self):
        stop = threading.Event()
        loop = self._loop(connect=lambda url: _FakeConnection(rows=[]), stop_event=stop)
        loop.request_shutdown()
        self.assertTrue(loop.stopping)
        loop.run_forever()  # returns immediately; must not spin or raise

    def test_run_forever_exits_after_one_cycle_when_stopped(self):
        stop = threading.Event()
        loop = self._loop(connect=lambda url: _FakeConnection(rows=[]), stop_event=stop)
        slept = []

        def stop_after_one(sleep_s):
            slept.append(sleep_s)
            stop.set()

        loop._sleep = stop_after_one
        loop.run_forever()
        self.assertEqual(slept, [2.0])


class _ListHandler(logging.Handler):
    """Capture formatted log records for assertions."""

    def __init__(self, records):
        super().__init__()
        self.records = records

    def emit(self, record):
        self.records.append(self.format(record))


# ---------------------------------------------------------------------------
# 4. Entry point, schema check, signal handling
# ---------------------------------------------------------------------------
class WorkerMainTests(unittest.TestCase):
    def _config(self):
        return WorkerConfig(
            database_url="postgresql://app_backend:x@host/db", environment="development", poll_interval_s=2
        )

    def test_main_config_error_returns_2(self):
        with mock.patch.object(worker_main.WorkerConfig, "from_env", side_effect=ConfigError("bad")):
            self.assertEqual(worker_main.main(), 2)

    def test_main_schema_error_returns_3(self):
        with mock.patch.object(worker_main.WorkerConfig, "from_env", return_value=self._config()), \
             mock.patch.object(worker_main, "verify_worker_schema", side_effect=ConfigError("missing")):
            self.assertEqual(worker_main.main(), 3)

    def test_main_db_error_returns_3(self):
        with mock.patch.object(worker_main.WorkerConfig, "from_env", return_value=self._config()), \
             mock.patch.object(worker_main, "verify_worker_schema", side_effect=RuntimeError("unsafe role")):
            self.assertEqual(worker_main.main(), 3)

    def test_main_clean_shutdown_returns_0(self):
        cfg = self._config()
        loop = WorkerLoop(cfg)
        loop.request_shutdown()
        with mock.patch.object(worker_main.WorkerConfig, "from_env", return_value=cfg), \
             mock.patch.object(worker_main, "verify_worker_schema", return_value=None), \
             mock.patch.object(worker_main, "WorkerLoop", return_value=loop):
            self.assertEqual(worker_main.main(), 0)

    def test_verify_worker_schema_reports_missing_and_closes_connection(self):
        conn = _FakeConnection()
        with mock.patch.object(worker_main, "connect", return_value=conn), \
             mock.patch.object(worker_main, "missing_schema_objects", return_value=["public.tenants (table)"]):
            with self.assertRaises(ConfigError):
                worker_main.verify_worker_schema(self._config())
        self.assertTrue(conn.closed)

    def test_signal_handlers_trigger_shutdown(self):
        stop = threading.Event()
        loop = WorkerLoop(self._config(), stop_event=stop)
        handlers = {}
        with mock.patch.object(signal, "signal", side_effect=lambda s, h: handlers.__setitem__(s, h)):
            worker_main._install_signal_handlers(loop)
        self.assertEqual(set(handlers), {signal.SIGTERM, signal.SIGINT})
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        self.assertTrue(loop.stopping)

    def test_worker_id_format(self):
        wid = default_worker_id()
        parts = wid.split(".")
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[1], str(os.getpid()))
        self.assertEqual(len(parts[2]), 8)


# ---------------------------------------------------------------------------
# 5. Logging hygiene and tenant isolation (static)
# ---------------------------------------------------------------------------
class LoggingHygieneTests(unittest.TestCase):
    def test_cycle_never_logs_credentials(self):
        secret = "s3cr3t-password"
        cfg = WorkerConfig(
            database_url=f"postgresql://app_backend:{secret}@host/db", environment="development"
        )
        loop = WorkerLoop(
            cfg, connect=lambda url: _FakeConnection(rows=[]), sleep=lambda s: None, jitter=lambda: 0.0
        )
        records = []
        capture = _ListHandler(records)
        logger = logging.getLogger("worker-cycle-test")
        logger.handlers = []
        logger.propagate = False
        logger.addHandler(capture)
        loop._logger = logger
        try:
            loop.run_once()
        finally:
            logger.removeHandler(capture)
        output = "\n".join(records)
        self.assertNotIn(secret, output)
        self.assertNotIn("postgresql://", output)

    def test_no_forbidden_log_argument_names(self):
        forbidden = {"body", "text", "wa_id", "customer_key", "recipient", "target", "token", "password", "secret"}
        offenders = []
        for path in _WORKER_DIR.glob("*.py"):
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "logger." in line or "self._logger." in line:
                    for name in forbidden:
                        if name in line:
                            offenders.append(f"{path.name}:{i}:{name}")
        self.assertEqual(offenders, [])


class TenantIsolationStaticTests(unittest.TestCase):
    def test_active_dispatch_tenants_is_the_only_cross_tenant_read(self):
        # TI-5 (S6-1, restored unchanged in S6-2.1): the worker package's only read is
        # app.active_dispatch_tenants(); it issues no direct "from public.*" table read. Tenant data
        # is read only by the dispatch services, on cursors from tenant_transaction (see
        # S621TenantIsolationStaticTests below for the additional S6-2.1 checks). S6-11 (J7) adds the
        # 0052 alert functions; their exact list is pinned in test_s6_11_alerts.py
        # (WorkerDatabaseSurfaceTests), and they read no tenant business data.
        sources = "\n".join(p.read_text(encoding="utf-8") for p in _WORKER_DIR.glob("*.py"))
        self.assertIn("app.active_dispatch_tenants()", sources)
        self.assertNotRegex(sources.lower(), r"\bfrom\s+public\.")


class S621TenantIsolationStaticTests(unittest.TestCase):
    """S6-2.1 additions (do not replace the S6-1 TI-5 test above)."""

    _ENGINE = pathlib.Path(worker_loop.__file__).resolve().parents[1] / "services" / "dispatch_engine.py"

    def test_worker_package_issues_no_table_sql_at_all(self):
        import re

        sources = "\n".join(p.read_text(encoding="utf-8") for p in _WORKER_DIR.glob("*.py")).lower()
        offenders = re.findall(r"\b(?:from|join|into|update)\s+public\.\w+", sources)
        self.assertEqual(offenders, [])

    def test_dispatch_engine_never_opens_its_own_connection(self):
        # Every engine query runs on the caller's cursor (the worker passes a tenant_transaction
        # cursor), so the engine cannot run outside tenant context.
        source = self._ENGINE.read_text(encoding="utf-8")
        for forbidden in ("saas.db", "connect(", "tenant_transaction(", "set_config", "set local role",
                          "reset role", "set role"):
            self.assertNotIn(forbidden, source)

    def test_worker_tenant_reads_go_through_tenant_transaction(self):
        import ast

        tree = ast.parse((_WORKER_DIR / "dispatch.py").read_text(encoding="utf-8"))
        engine_calls = {"actionable_conversations", "message_payload", "claim_head", "record_outcome",
                        "record_late_evidence", "expire_claims"}
        for func in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            called = {c.func.id for c in ast.walk(func) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
            if called & engine_calls:
                self.assertIn("tenant_transaction", called, f"{func.name} queries outside tenant_transaction")


# ---------------------------------------------------------------------------
# 6. Database integration (real app_backend path; skips without a test DB)
# ---------------------------------------------------------------------------
class WorkerDatabaseTests(SaasDatabaseTestCase):
    def _app_url(self):
        url = app_backend_test_url()
        if not url:
            self.skipTest("SAAS_TEST_APP_DATABASE_URL not configured")
        return url

    def test_active_dispatch_tenants_returns_seeded_active_tenants(self):
        url = self._app_url()
        loop = WorkerLoop(WorkerConfig(database_url=url, environment="development"), sleep=lambda s: None, jitter=lambda: 0.0)
        result = loop.run_once()
        self.assertTrue(result.ok)
        seen = loop._active_tenants()
        self.assertIn(TENANT_ONE_ID, seen)
        self.assertIn(TENANT_TWO_ID, seen)

    def test_worker_connects_as_app_backend_role_only(self):
        from saas.db import connect

        url = self._app_url()
        conn = connect(url)  # raises if the role is not app_backend / unsafe
        try:
            with conn.cursor() as cursor:
                cursor.execute("select current_user")
                self.assertEqual(cursor.fetchone()[0], "app_backend")
        finally:
            conn.close()

    def test_per_tenant_context_is_scoped(self):
        # S6-1 (restored in S6-2.1): each tenant step runs inside its own tenant transaction and
        # observes exactly that tenant id through app.current_tenant_id().
        url = self._app_url()
        loop = WorkerLoop(WorkerConfig(database_url=url, environment="development"))
        self.assertEqual(loop._run_tenant(TENANT_ONE_ID), TENANT_ONE_ID)
        self.assertEqual(loop._run_tenant(TENANT_TWO_ID), TENANT_TWO_ID)

    def test_per_tenant_jobs_are_not_run_by_default(self):
        # S6-2 addition (kept, separate from the S6-1 test above): with no jobs selected the
        # tenant step runs no dispatch job.
        url = self._app_url()
        cfg = WorkerConfig(database_url=url, environment="development")  # worker_jobs = ()
        jobs = {"j3_fifo": mock.Mock(), "j4_expiry": mock.Mock()}
        loop = WorkerLoop(cfg, jobs=jobs)
        self.assertEqual(loop._run_tenant(TENANT_ONE_ID), TENANT_ONE_ID)
        self.assertEqual(loop._run_tenant(TENANT_TWO_ID), TENANT_TWO_ID)
        jobs["j3_fifo"].assert_not_called()
        jobs["j4_expiry"].assert_not_called()

    def test_worker_reads_are_rls_scoped(self):
        from saas.tenant_context import tenant_transaction

        url = self._app_url()
        with tenant_transaction(TENANT_ONE_ID, url) as cursor:
            cursor.execute("select count(*) from public.customers where tenant_id = %s", (TENANT_TWO_ID,))
            visible = cursor.fetchone()[0]
        # Acting as tenant ONE, tenant TWO's customers must be invisible (RLS filter).
        self.assertEqual(visible, 0)


# ---------------------------------------------------------------------------
# 7. Environment isolation (S6-1.1 remediation of H-1)
# ---------------------------------------------------------------------------
class WorkerEnvironmentIsolationTests(unittest.TestCase):
    def test_valid_development_config(self):
        cfg = WorkerConfig.from_env(_env())  # development + loopback
        self.assertEqual(cfg.environment, "development")

    def test_missing_environment_fails_closed(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {"SAAS_DATABASE_URL": "postgresql://app_backend:secret@127.0.0.1:5432/postgres"}
            )

    def test_valid_staging_config(self):
        cfg = WorkerConfig.from_env(
            {
                "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@{_STAGING_HOST}:5432/postgres",
                "SAAS_ENVIRONMENT": "staging",
                "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
                "SAAS_STAGING_DB_HOST": _STAGING_HOST,
            }
        )
        self.assertEqual(cfg.environment, "staging")

    def test_valid_production_config_supabase(self):
        cfg = WorkerConfig.from_env(
            {
                "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@db.{_PROD_REF}.supabase.co:5432/postgres",
                "SAAS_ENVIRONMENT": "production",
                "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
            }
        )
        self.assertEqual(cfg.environment, "production")

    def test_valid_production_config_explicit_host(self):
        cfg = WorkerConfig.from_env(
            {
                "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@{_PROD_HOST}:5432/postgres",
                "SAAS_ENVIRONMENT": "production",
                "SAAS_PRODUCTION_DB_HOST": _PROD_HOST,
            }
        )
        self.assertEqual(cfg.environment, "production")

    def test_staging_with_production_dsn_fails(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@db.{_PROD_REF}.supabase.co:5432/postgres",
                    "SAAS_ENVIRONMENT": "staging",
                    "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
                    "SAAS_STAGING_DB_HOST": _STAGING_HOST,
                }
            )

    def test_staging_with_wrong_host_fails(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": "postgresql://app_backend:secret@other.internal:5432/postgres",
                    "SAAS_ENVIRONMENT": "staging",
                    "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
                    "SAAS_STAGING_DB_HOST": _STAGING_HOST,
                }
            )

    def test_staging_requires_production_ref(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@{_STAGING_HOST}:5432/postgres",
                    "SAAS_ENVIRONMENT": "staging",
                    "SAAS_STAGING_DB_HOST": _STAGING_HOST,
                }
            )

    def test_staging_requires_staging_host(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@{_STAGING_HOST}:5432/postgres",
                    "SAAS_ENVIRONMENT": "staging",
                    "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
                }
            )

    def test_production_with_staging_dsn_fails(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@{_STAGING_HOST}:5432/postgres",
                    "SAAS_ENVIRONMENT": "production",
                    "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
                    "SAAS_STAGING_DB_HOST": _STAGING_HOST,
                }
            )

    def test_production_unknown_target_fails(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": "postgresql://app_backend:secret@random.example.com:5432/postgres",
                    "SAAS_ENVIRONMENT": "production",
                    "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
                    "SAAS_STAGING_DB_HOST": _STAGING_HOST,
                }
            )

    def test_production_ambiguous_target_fails(self):
        a, b = "a" * 20, "b" * 20
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": f"postgresql://app_backend:secret@db.{a}.{b}.supabase.co:5432/postgres",
                    "SAAS_ENVIRONMENT": "production",
                    "SAAS_PRODUCTION_PROJECT_REF": _PROD_REF,
                }
            )


# ---------------------------------------------------------------------------
# 8. DSN security and configuration-error logging (S6-1.1)
# ---------------------------------------------------------------------------
class WorkerDsnSecurityTests(unittest.TestCase):
    def test_standard_postgres_url_accepted(self):
        cfg = WorkerConfig.from_env(
            _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres")
        )
        self.assertEqual(cfg.environment, "development")

    def test_host_override_parameter_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres?host=evil")
            )

    def test_urlencoded_host_override_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres?%68ost=evil")
            )

    def test_duplicate_host_parameters_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres?host=a&host=b")
            )

    def test_hostaddr_override_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres?hostaddr=1.2.3.4")
            )

    def test_user_override_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres?user=service_role")
            )

    def test_non_redirecting_parameter_allowed(self):
        # sslmode is harmless and must not be rejected (narrower than a blanket query rejection).
        cfg = WorkerConfig.from_env(
            _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres?sslmode=require")
        )
        self.assertEqual(cfg.environment, "development")

    def test_fragment_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(
                _env(SAAS_DATABASE_URL="postgresql://app_backend:secret@127.0.0.1:5432/postgres#frag")
            )

    def test_alternative_scheme_accepted(self):
        cfg = WorkerConfig.from_env(
            _env(SAAS_DATABASE_URL="postgres://app_backend:secret@127.0.0.1:5432/postgres")
        )
        self.assertEqual(cfg.environment, "development")

    def test_unsupported_dsn_syntax_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env(_env(SAAS_DATABASE_URL="postgresql:///somedb"))


class WorkerConfigLoggingTests(unittest.TestCase):
    def test_config_errors_never_leak_credentials(self):
        secret = "sup3r-secret-password"
        with self.assertRaises(ConfigError) as ctx:
            WorkerConfig.from_env(
                {
                    "SAAS_DATABASE_URL": f"postgresql://app_backend:{secret}@127.0.0.1:5432/postgres?host=evil",
                    "SAAS_ENVIRONMENT": "development",
                }
            )
        message = str(ctx.exception)
        self.assertNotIn(secret, message)
        self.assertNotIn("postgresql://", message)

    def test_config_errors_never_leak_full_dsn(self):
        dsn = "postgresql://app_backend:sekrit-pw@db.example.com:5432/postgres"
        with self.assertRaises(ConfigError) as ctx:
            WorkerConfig.from_env({"SAAS_DATABASE_URL": dsn, "SAAS_ENVIRONMENT": "development"})
        message = str(ctx.exception)
        self.assertNotIn(dsn, message)
        self.assertNotIn("sekrit-pw", message)