"""Worker loop (S6-1): cycle scheduler, tenant iteration, circuit breaker, job selection.

The skeleton owns the loop shape but **no jobs**. Each cycle:

1. connects as ``app_backend`` and reads ``app.active_dispatch_tenants()`` -- the single
   allowed cross-tenant read (``SECURITY_AND_TENANT_ISOLATION.md`` TI-5; INV-8);
2. round-robins over the active tenants and runs each tenant's *selected* jobs inside a
   ``tenant_transaction`` (RLS-scoped). In S6-1 the job set is empty, so the loop only
   proves tenant context with one tenant-scoped read;
3. logs a ``worker_cycle`` heartbeat.

Database back-off (up to 60 s) and the per-tenant circuit breaker are the other foundations
laid here (FI-15, TI-2). Nothing here claims, sends, or delivers anything.

S6-2.1: the tenant step first proves its tenant context (``app.current_tenant_id()`` must equal
the tenant being run, the S6-1 behaviour restored) and then runs the selected jobs, checking the
stop event before every job; J3/J4 receive the stop predicate and check it before every claim
(F-01). A failed job is reported as such (``worker_tenant code=JOB_FAILED``; the cycle result is
``JOB_FAILED``) and an adapter fault or provider configuration error suspends J3 (F-02).
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from platform_admin.config import ConfigError
from platform_admin.services.provider import ProviderConfigurationError, validate_provider
from saas import db_errors
from saas.db import connect as _app_connect
from saas.tenant_context import tenant_transaction

from .config import WorkerConfig, default_worker_id

logger = logging.getLogger("platform_admin.worker")

#: The 0046 helper ``app.active_dispatch_tenants()`` is a SECURITY DEFINER owned by
#: ``saas_platform_provisioner`` with EXECUTE granted to ``app_backend`` only; it returns
#: active tenant ids and nothing else.
ACTIVE_TENANTS_SQL = "select * from app.active_dispatch_tenants()"

#: Hard ceiling for the cycle back-off when the database is unavailable.
_BACKOFF_MAXIMUM_S = 60.0

#: Circuit breaker: open after this many consecutive tenant failures, then re-trial after
#: a cool-down. Kept small so tests exercise real open/close traffic without waiting.
_CIRCUIT_THRESHOLD = 3
_CIRCUIT_COOL_DOWN_S = 30.0

#: After an adapter fault J3 is suspended in this worker for this long (one trial claim per
#: cool-down at most), so a broken adapter cannot sweep the queue into ``uncertain`` (F-02).
_ADAPTER_FAULT_COOL_DOWN_S = 300.0

#: The tenant step's context proof (restored S6-1 behaviour, S61-04).
TENANT_CONTEXT_SQL = "select app.current_tenant_id()::text"


class TenantContextError(RuntimeError):
    """The tenant transaction did not carry the expected tenant context."""


class DatabaseBackoff:
    """Exponential back-off between cycles, reset on a successful cycle."""

    def __init__(self, initial_s: float, maximum_s: float = _BACKOFF_MAXIMUM_S, factor: float = 2.0):
        self.initial_s = float(initial_s)
        self.maximum_s = float(maximum_s)
        self.factor = float(factor)
        self._current = self.initial_s

    def current(self) -> float:
        return self._current

    def failure(self) -> float:
        """Return how long to sleep now and grow the back-off for next time."""
        sleep_for = self._current
        self._current = min(self.maximum_s, self._current * self.factor)
        return sleep_for

    def success(self) -> None:
        self._current = self.initial_s


class TenantCircuitBreaker:
    """Per-tenant circuit breaker.

    One tenant's outage opens only its own breaker, so other tenants keep cycling (TI-2).
    A breaker opens after ``threshold`` consecutive failures and stays open for
    ``cool_down_s`` before one trial is allowed through.
    """

    def __init__(
        self,
        *,
        threshold: int = _CIRCUIT_THRESHOLD,
        cool_down_s: float = _CIRCUIT_COOL_DOWN_S,
        now: Callable[[], float] = time.monotonic,
    ):
        self.threshold = threshold
        self.cool_down_s = cool_down_s
        self._now = now
        # Missing key means "closed, no failures". Open state stores the open timestamp.
        self._consecutive: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}

    def record_failure(self, tenant_id: str) -> None:
        if tenant_id in self._opened_at:
            return  # already open; keep the existing open timestamp
        self._consecutive[tenant_id] = self._consecutive.get(tenant_id, 0) + 1
        if self._consecutive[tenant_id] >= self.threshold:
            self._opened_at[tenant_id] = self._now()

    def record_success(self, tenant_id: str) -> None:
        self._consecutive.pop(tenant_id, None)
        self._opened_at.pop(tenant_id, None)

    def is_open(self, tenant_id: str) -> bool:
        opened = self._opened_at.get(tenant_id)
        if opened is None:
            return False
        if self._now() - opened >= self.cool_down_s:
            # Allow one trial through; the next failure re-opens it.
            self._opened_at.pop(tenant_id, None)
            self._consecutive.pop(tenant_id, None)
            return False
        return True

    def allows(self, tenant_id: str) -> bool:
        return not self.is_open(tenant_id)
@dataclass(frozen=True)
class CycleResult:
    """Outcome of one worker cycle, for tests and for the heartbeat log."""

    ok: bool
    tenants_seen: int
    tenants_run: int
    code: str
    duration_ms: int = 0
    tenants_failed: int = 0


class WorkerLoop:
    """Runs the worker cycle (tenant round-robin + selected jobs) until shutdown is requested."""

    def __init__(
        self,
        config: WorkerConfig,
        *,
        stop_event: threading.Event | None = None,
        connect: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] | None = None,
        now: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
        worker_id: str | None = None,
        provider=None,
        jobs: dict[str, Callable[[str], None]] | None = None,
        alerts=None,
        bot_provider=None,
        lead_provider=None,
    ):
        self.config = config
        # D-11: the AI provider J8 evaluates with (not the outbound WhatsApp provider).
        self._bot_provider = bot_provider
        # J9 (T1036): the small-model AI client lead qualification extracts facts with.
        self._lead_provider = lead_provider
        if jobs is None and "j8_evaluations" in config.worker_jobs and bot_provider is None:
            raise ConfigError("j8_evaluations cannot run: no AI provider is configured (OPENAI_API_KEY).")
        self._stop_event = stop_event or threading.Event()
        self._connect = connect or _app_connect
        # Interruptible sleep (S6-2 M-1): SIGTERM wakes the loop even mid-back-off.
        self._sleep = sleep if sleep is not None else self._stop_event.wait
        self._jitter = jitter if jitter is not None else (lambda: random.uniform(0.0, 0.5))
        self._now = now
        self._logger = logger or logging.getLogger("platform_admin.worker")
        self.worker_id = worker_id or default_worker_id()
        self._provider = provider
        if jobs is None and "j3_fifo" in config.worker_jobs:
            # F-02: fail closed at construction; J3 never runs without a usable provider.
            try:
                validate_provider(provider)
            except ProviderConfigurationError as error:
                raise ConfigError(f"j3_fifo cannot run: {error}") from error
        self._backoff = DatabaseBackoff(float(config.poll_interval_s))
        self._breakers = TenantCircuitBreaker()
        self._cursor = 0  # round-robin cursor over the active tenant list
        self._j3_suspended_until = 0.0
        from . import dispatch as dispatch_job  # noqa: PLC0415 - defer import

        self._dispatch = dispatch_job
        self._backlog = dispatch_job.OutcomeBacklog(now=now)
        # J7 (S6-11): alerts, tenant scans, heartbeat and notifications. Only when selected.
        if alerts is None and "j7_diagnostics" in config.worker_jobs:
            from .alerts import Alerts  # noqa: PLC0415 - defer import

            alerts = Alerts(config.database_url, worker_id=self.worker_id, heartbeat_s=config.heartbeat_s,
                            connect=self._connect)
        self.alerts = alerts if "j7_diagnostics" in config.worker_jobs else None
        self._jobs = jobs if jobs is not None else self._build_jobs()

    def _build_jobs(self) -> dict[str, Callable[[str], None]]:
        dispatch_job = self._dispatch
        return {
            "j3_fifo": lambda tenant_id: dispatch_job.run_dispatch(
                tenant_id,
                self.config,
                self._provider,
                self._logger,
                should_stop=self._stop_event.is_set,
                backlog=self._backlog,
                alert=self.alerts.raise_tenant if self.alerts is not None else None,
            ),
            "j4_expiry": lambda tenant_id: dispatch_job.run_expiry(
                tenant_id, self.config, self._logger, should_stop=self._stop_event.is_set
            ),
            "j7_diagnostics": lambda tenant_id: self.alerts.tenant_scan(tenant_id),
            "j8_evaluations": self._run_evaluations,
            "j9_leads": self._run_leads,
            "j10_catalogue_sync": self._run_catalogue_sync,
        }

    def _run_evaluations(self, tenant_id: str) -> None:
        """J8 (D-11): run at most one queued bot evaluation for this tenant."""
        from saas.quality import evaluation as _evaluation  # noqa: PLC0415 - defer import

        _evaluation.run_queued(self.config.database_url, tenant_id, self._bot_provider,
                               worker_id=self.worker_id, should_stop=self._stop_event.is_set)

    def _run_leads(self, tenant_id: str) -> None:
        """J9 (T1036): lead facts, scores and stages for this tenant. Does nothing unless
        LEAD_QUALIFICATION_ENABLED is on; never part of the reply path."""
        from saas import lead_qualification  # noqa: PLC0415 - defer import

        lead_qualification.run_tenant(self.config.database_url, tenant_id, self._lead_provider,
                                      should_stop=self._stop_event.is_set)

    def _run_catalogue_sync(self, tenant_id: str) -> None:
        """J10 (T1055): push this tenant's catalogue to its linked Meta catalogue. Debounced to one
        look per minute per tenant; does nothing for a tenant with no link (or before migration 0075)."""
        import os  # noqa: PLC0415
        from types import SimpleNamespace  # noqa: PLC0415

        from platform_admin.services import whatsapp_catalogue  # noqa: PLC0415

        # Only the settings the sync reads: the worker's own app_backend DSN, the Graph version and
        # the platform's public URL (the fallback item link for products with no link of their own).
        shim = SimpleNamespace(
            app_database_url=self.config.database_url,
            public_url=(os.environ.get("PLATFORM_PUBLIC_URL", "") or "").strip() or None,
            whatsapp_graph_api_version=(os.environ.get("WHATSAPP_GRAPH_API_VERSION", "") or "v21.0").strip())
        whatsapp_catalogue.run_due_sync(shim, tenant_id)

    def request_shutdown(self) -> None:
        """Stop claiming and exit the loop at the next cycle boundary."""
        self._stop_event.set()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    def run_forever(self) -> None:
        while not self._stop_event.is_set():
            self.run_once()
            if not self._stop_event.is_set():
                self._sleep(self._backoff.current() + self._jitter())

    def run_once(self) -> CycleResult:
        started = self._now()
        try:
            tenants = self._active_tenants()
        except Exception as error:  # noqa: BLE001 - classify and continue, never crash the loop
            code = "DB_UNAVAILABLE" if db_errors.is_db_unavailable(error) else "ERROR"
            if code == "DB_UNAVAILABLE":
                self._backoff.failure()
                self._logger.warning(
                    "worker_cycle code=%s worker_id=%s", code, self.worker_id
                )
            else:
                self._logger.exception(
                    "worker_cycle code=%s worker_id=%s", code, self.worker_id
                )
            return CycleResult(
                ok=False,
                tenants_seen=0,
                tenants_run=0,
                code=code,
                duration_ms=int((self._now() - started) * 1000),
            )

        self._backoff.success()

        ran = 0
        failed = 0
        for tenant_id in self._select_tenants(tenants):
            if self._stop_event.is_set():
                break
            if not self._breakers.allows(tenant_id):
                self._logger.info("worker_tenant code=SKIPPED tenant_id=%s", tenant_id)
                continue
            try:
                self._run_tenant(tenant_id)
            except Exception as error:  # noqa: BLE001 - a tenant fault must not stop the loop
                failed += 1
                if db_errors.is_db_unavailable(error):
                    self._breakers.record_failure(tenant_id)
                    self._logger.warning(
                        "worker_tenant code=TENANT_DB_UNAVAILABLE tenant_id=%s", tenant_id
                    )
                else:
                    self._logger.exception(
                        "worker_tenant code=ERROR tenant_id=%s", tenant_id
                    )
                continue
            self._breakers.record_success(tenant_id)
            ran += 1

        if self.alerts is not None and not self._stop_event.is_set():
            try:
                self.alerts.cycle()  # heartbeat + notification pass (never raises by design)
            except Exception as error:  # noqa: BLE001 - J7 must never break the loop
                self._logger.error("worker_j7 code=J7_FAILED worker_id=%s error=%s", self.worker_id,
                                   type(error).__name__)

        duration_ms = int((self._now() - started) * 1000)
        j3_suspended = "j3_fifo" in self.config.worker_jobs and self._now() < self._j3_suspended_until
        if failed:
            code = "JOB_FAILED"
        elif j3_suspended:
            code = "J3_SUSPENDED"  # a selected job is not running: never report a healthy cycle
        else:
            code = "OK"
        self._logger.info(
            "worker_cycle code=%s worker_id=%s tenants=%d ran=%d failed=%d ms=%d",
            code,
            self.worker_id,
            len(tenants),
            ran,
            failed,
            duration_ms,
        )
        return CycleResult(
            ok=code == "OK",
            tenants_seen=len(tenants),
            tenants_run=ran,
            code=code,
            duration_ms=duration_ms,
            tenants_failed=failed,
        )

    # -- internals ------------------------------------------------------------

    def _active_tenants(self) -> list[str]:
        """Return active tenant ids via the single permitted cross-tenant read."""
        conn = self._connect(self.config.database_url)
        try:
            with conn.cursor() as cursor:
                cursor.execute(ACTIVE_TENANTS_SQL)
                return [str(row[0]) for row in cursor.fetchall() if row[0] is not None]
        finally:
            conn.close()

    def _select_tenants(self, tenants: Sequence[str]) -> list[str]:
        """Round-robin up to ``tenant_batch`` tenants, wrapping around the list."""
        n = len(tenants)
        if n == 0:
            return []
        batch = min(max(1, self.config.tenant_batch), n)
        start = self._cursor % n
        self._cursor = (start + batch) % n
        return [tenants[(start + i) % n] for i in range(batch)]

    def _tenant_context(self, tenant_id: str) -> str:
        """Prove the tenant context: one RLS-scoped read of ``app.current_tenant_id()``."""
        with tenant_transaction(tenant_id, self.config.database_url) as cursor:
            cursor.execute(TENANT_CONTEXT_SQL)
            row = cursor.fetchone()
        seen = str(row[0]) if row and row[0] is not None else None
        if seen != str(tenant_id):
            raise TenantContextError("tenant transaction carried an unexpected tenant id")
        return seen

    def _run_tenant(self, tenant_id: str) -> str:
        """Prove the tenant context, then run this tenant's selected jobs.

        Returns the tenant id observed inside the tenant transaction (the S6-1 contract). Each
        job manages its own RLS-scoped transactions (the dispatch claim/outcome and the provider
        call straddle separate transactions). The stop event is checked before every job. A
        failing job does not prevent the tenant's other jobs from running; the first failure is
        re-raised afterwards so the cycle reports it (and a database outage still trips the
        tenant's circuit breaker).
        """
        seen = self._tenant_context(tenant_id)
        first_error: Exception | None = None
        for name, job in self._jobs.items():
            if name not in self.config.worker_jobs:
                continue
            if self._stop_event.is_set():
                break
            if name == "j3_fifo" and self._now() < self._j3_suspended_until:
                self._logger.warning(
                    "worker_job code=J3_SUSPENDED tenant_id=%s worker_id=%s", tenant_id, self.worker_id
                )
                continue
            try:
                job(tenant_id)
            except Exception as error:  # noqa: BLE001 - reported below, other jobs still run
                if name == "j7_diagnostics":
                    # S6-11 (srg W-1): J7 must never block or delay dispatch. Its failure is logged
                    # and retried on a later scan; it is not a tenant failure, so it neither fails the
                    # cycle nor counts towards the tenant's circuit breaker.
                    self._logger.error("worker_j7 code=J7_FAILED tenant_id=%s worker_id=%s error=%s",
                                       tenant_id, self.worker_id, type(error).__name__)
                    continue
                if isinstance(error, self._dispatch.AdapterFault):
                    self._j3_suspended_until = self._now() + _ADAPTER_FAULT_COOL_DOWN_S
                elif isinstance(error, ProviderConfigurationError):
                    self._j3_suspended_until = float("inf")
                if self.alerts is not None and name == "j3_fifo" and isinstance(
                        error, (self._dispatch.AdapterFault, ProviderConfigurationError)):
                    self.alerts.raise_platform("dispatch_suspended", f"j3.{type(error).__name__}")
                self._logger.error(
                    "worker_tenant code=JOB_FAILED job=%s tenant_id=%s error=%s",
                    name, tenant_id, type(error).__name__,
                )
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error
        return seen