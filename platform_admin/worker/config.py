"""Worker configuration, read from the server environment only.

The worker is a separately supervised service (``python -m platform_admin.worker``). It
depends on the tenant application database -- the ``app_backend`` login -- and its own
``S6_*`` tuning; it must not require the dashboard's ``PLATFORM_SECRET_KEY``, Supabase keys,
or the platform admin database.

``WorkerConfig.from_env()`` fails closed when required configuration is missing or unsafe.
Unlike the dashboard ``Settings`` (which treats an absent ``SAAS_ENVIRONMENT`` as
``production`` for backwards compatibility), the worker **requires** ``SAAS_ENVIRONMENT``
explicitly and enforces a database-isolation guard, so a worker can never silently connect
to the wrong environment. ``WorkerConfig.__repr__`` never exposes the DSN.
"""

from __future__ import annotations

import os
import socket
import uuid
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from platform_admin.config import ConfigError, FORBIDDEN_DB_USERS, LOOPBACK_HOSTS, project_refs
from platform_admin.services.provider import PROVIDER_TIMEOUT_S

DATABASE_URL_ENV = "SAAS_DATABASE_URL"
ENVIRONMENT_ENV = "SAAS_ENVIRONMENT"
PRODUCTION_PROJECT_REF_ENV = "SAAS_PRODUCTION_PROJECT_REF"
STAGING_DB_HOST_ENV = "SAAS_STAGING_DB_HOST"
PRODUCTION_DB_HOST_ENV = "SAAS_PRODUCTION_DB_HOST"

POLL_INTERVAL_ENV = "S6_POLL_INTERVAL_S"
LEASE_ENV = "S6_LEASE_S"
HEARTBEAT_ENV = "S6_HEARTBEAT_S"
MAX_ATTEMPTS_ENV = "S6_MAX_ATTEMPTS"
TENANT_BATCH_ENV = "S6_TENANT_BATCH"
MAX_INFLIGHT_SENDS_ENV = "S6_MAX_INFLIGHT_SENDS"
DB_POOL_MAX_ENV = "S6_DB_POOL_MAX"
WORKER_JOBS_ENV = "S6_WORKER_JOBS"

#: Worker environments. The worker requires an explicit value (no silent default) and treats
#: ``development`` as a loopback-only, disposable-database environment.
WORKER_ENVIRONMENTS = ("production", "staging", "development")

#: libpq connection parameters that can silently redirect the connection to a different host
#: or login. Rejecting only this set (rather than every query parameter, as the web's
#: ``dsn_override_reason`` does for the staging path) preserves harmless parameters such as
#: ``sslmode`` while still refusing any connection-string redirect.
_DSN_REDIRECT_PARAMS = frozenset(
    {"host", "hostaddr", "port", "dbname", "service", "options", "user"}
)

#: Job keys planned for later stages (INBOUND_WORKER_IMPLEMENTATION.md / TARGET_ARCHITECTURE.md
#: J1..J7). S6-1 implements none of them.
JOB_KEYS = (
    "j1_inbound",
    "j2_resume",
    "j3_fifo",
    "j4_expiry",
    "j5_pdf",
    "j6_notify",
    "j7_diagnostics",
    "j8_evaluations",
    "j9_leads",
    "j10_catalogue_sync",
)

#: Jobs this build can run. S6-2 enables the FIFO dispatcher (J3) and the claim-expiry sweeper (J4);
#: S6-11 enables J7 (operational alerts, heartbeat; needs migration 0052); D-11 adds J8 (queued bot
#: evaluations; needs migration 0053 and an AI key). Configuring an unknown job still fails closed.
KNOWN_JOBS: frozenset[str] = frozenset({"j3_fifo", "j4_expiry", "j7_diagnostics", "j8_evaluations",
                                        "j9_leads", "j10_catalogue_sync"})

#: J8 runs one evaluation for minutes at a time; sharing a process would delay customer
#: dispatch (J3/J4) behind it, so J8 must run in a worker of its own (D-11).
#: J9 (T1036, lead qualification) makes an AI call per customer, so it also gets a worker of its own.
EXCLUSIVE_JOBS: frozenset[str] = frozenset({"j8_evaluations", "j9_leads"})

_DEFAULT_POLL_INTERVAL_S = 2

#: The claim lease must outlive one claim + provider call + outcome write. Margin: the claim and
#: outcome transactions, each bounded by connect (5 s) + statement (15 s) timeouts by default
#: (``saas.db_errors``): 2 x 20 s = 40 s. Minimum lease = 10 s provider deadline + 40 s = 50 s;
#: the approved lease is 60 s. A shorter lease would let J4 expire live calls (S6-2.1, F-03).
LEASE_MARGIN_S = 40
MINIMUM_LEASE_S = int(PROVIDER_TIMEOUT_S) + LEASE_MARGIN_S


def default_worker_id() -> str:
    """Stable-per-process worker identity: host + pid + short uuid (never a credential)."""
    host = socket.gethostname() or "unknown"
    return f"{host}.{os.getpid()}.{uuid.uuid4().hex[:8]}"


def _database_user(url: str) -> str | None:
    try:
        return urlsplit(url).username
    except ValueError:
        return None


def _database_host(url: str) -> str | None:
    """Lower-cased hostname of a DSN, or ``None`` when it cannot be determined."""
    try:
        return (urlsplit(url).hostname or "").lower() or None
    except ValueError:
        return None


def _bounded_int(
    environ: dict[str, str], name: str, default: int, minimum: int, maximum: int | None
) -> int:
    raw = (environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer; got {raw!r}.") from None
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is not None:
            raise ConfigError(f"{name} must be between {minimum} and {maximum}.")
        raise ConfigError(f"{name} must be at least {minimum}.")
    return value


def _job_selection(environ: dict[str, str]) -> tuple[str, ...]:
    raw = (environ.get(WORKER_JOBS_ENV) or "").strip()
    if not raw:
        return ()
    jobs = tuple(job for job in (part.strip().lower() for part in raw.split(",")) if job)
    unknown = [job for job in jobs if job not in KNOWN_JOBS]
    if unknown:
        raise ConfigError(
            "S6_WORKER_JOBS names jobs this build cannot run: "
            + ", ".join(sorted(set(unknown)))
            + ". Available jobs: " + ", ".join(sorted(KNOWN_JOBS)) + "."
        )
    exclusive = sorted(set(jobs) & EXCLUSIVE_JOBS)
    if exclusive and len(set(jobs)) > 1:
        raise ConfigError(
            f"{exclusive[0]} must run in its own worker process (S6_WORKER_JOBS={exclusive[0]}): "
            "it runs for minutes at a time and would delay the other jobs."
        )
    return jobs


def _dsn_redirect_reason(url: str) -> str | None:
    """Why ``url`` carries a connection-redirecting parameter or fragment, else ``None``.

    libpq accepts connection parameters in the URI query string, so ``?host=`` / ``?hostaddr=``
    redirect the connection and ``?user=`` overrides the login -- all while ``urlsplit`` keeps
    reporting the literal host. This rejects exactly the parameters that can change the
    connection target (``host``, ``hostaddr``, ``port``, ``dbname``, ``service``, ``options``,
    ``user``) plus a URL fragment, decoding and lower-casing names (so ``?%68ost=`` and
    duplicate parameters are caught too). Only parameter *names* are reported, never values.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "it cannot be parsed"
    if parts.fragment:
        return "it carries a URL fragment"
    redirecting: list[str] = []
    for part in parts.query.split("&"):
        if not part:
            continue
        name = unquote(part.split("=", 1)[0]).strip().lower()
        if name in _DSN_REDIRECT_PARAMS and name not in redirecting:
            redirecting.append(name)
    if redirecting:
        return "it carries connection-redirecting parameters (" + ", ".join(sorted(redirecting)) + ")"
    return None


def _worker_environment_guard(environ: dict[str, str], raw_url: str) -> str:
    """Validate ``SAAS_ENVIRONMENT`` and prove ``raw_url`` targets that environment.

    Returns the canonical environment name. Raises :class:`ConfigError` when the environment
    is missing or unsupported, when the DSN can silently redirect the connection, or when the
    DSN does not match the declared environment (never silent for a mismatch or an ambiguous
    target).
    """
    environment = (environ.get(ENVIRONMENT_ENV) or "").strip().lower()
    if not environment:
        raise ConfigError(
            f"{ENVIRONMENT_ENV} is required for the worker; set it to one of: "
            + ", ".join(WORKER_ENVIRONMENTS)
            + ". The worker never silently assumes an environment."
        )
    if environment not in WORKER_ENVIRONMENTS:
        raise ConfigError(
            f"{ENVIRONMENT_ENV} must be one of: " + ", ".join(WORKER_ENVIRONMENTS) + "."
        )

    reason = _dsn_redirect_reason(raw_url)
    if reason:
        raise ConfigError(f"{DATABASE_URL_ENV} is refused because {reason}.")

    host = _database_host(raw_url)
    refs = project_refs(raw_url)
    production_ref = (environ.get(PRODUCTION_PROJECT_REF_ENV) or "").strip().lower()

    if environment == "development":
        if host not in LOOPBACK_HOSTS:
            raise ConfigError(
                "A development worker must use a loopback/disposable database "
                f"(got {host or 'no host'!r}); it must never connect to a remote database."
            )
        return environment

    if environment == "staging":
        if not production_ref:
            raise ConfigError(
                f"{PRODUCTION_PROJECT_REF_ENV} is required when {ENVIRONMENT_ENV}=staging, "
                "so the boot can prove it is not pointing at production."
            )
        if production_ref in refs:
            raise ConfigError(
                f"{DATABASE_URL_ENV} resolves to the production project ({production_ref}); "
                "a staging worker must not connect to production."
            )
        staging_host = (environ.get(STAGING_DB_HOST_ENV) or "").strip().lower()
        if not staging_host:
            raise ConfigError(f"{STAGING_DB_HOST_ENV} is required when {ENVIRONMENT_ENV}=staging.")
        if host != staging_host:
            raise ConfigError(
                f"{DATABASE_URL_ENV} does not use the host named by {STAGING_DB_HOST_ENV}; "
                "staging must point at its own database host."
            )
        return environment

    # production
    if len(refs) > 1:
        raise ConfigError(
            f"{DATABASE_URL_ENV} is ambiguous (multiple project references); refusing."
        )
    staging_host = (environ.get(STAGING_DB_HOST_ENV) or "").strip().lower()
    if staging_host and host == staging_host:
        raise ConfigError(
            f"{DATABASE_URL_ENV} points at the staging host ({staging_host}); "
            "a production worker must not connect to staging."
        )
    if production_ref and production_ref in refs:
        return environment
    production_host = (environ.get(PRODUCTION_DB_HOST_ENV) or "").strip().lower()
    if production_host and host == production_host:
        return environment
    raise ConfigError(
        f"{DATABASE_URL_ENV} is not an identifiable production database. Set "
        f"{PRODUCTION_PROJECT_REF_ENV} (Supabase) or {PRODUCTION_DB_HOST_ENV} (explicit host) "
        "to pin the production target; refusing an unknown or ambiguous target."
    )


@dataclass(frozen=True)
class WorkerConfig:
    """Validated worker settings. ``database_url`` is the ``app_backend`` DSN.

    ``environment`` has no default: it must be supplied explicitly (the worker never silently
    assumes one), and ``from_env`` enforces the database-isolation guard before constructing.
    """

    database_url: str
    environment: str
    worker_jobs: tuple[str, ...] = ()
    poll_interval_s: int = _DEFAULT_POLL_INTERVAL_S
    lease_s: int = 60
    heartbeat_s: int = 10
    max_attempts: int = 5
    tenant_batch: int = 10
    max_inflight_sends: int = 10
    db_pool_max: int = 2

    def __post_init__(self) -> None:
        if self.lease_s < MINIMUM_LEASE_S:
            raise ConfigError(
                f"{LEASE_ENV} must be at least {MINIMUM_LEASE_S} s (the {PROVIDER_TIMEOUT_S:g} s provider "
                f"timeout plus a {LEASE_MARGIN_S} s margin for the claim and outcome transactions); "
                f"got {self.lease_s}."
            )

    def __repr__(self) -> str:  # pragma: no cover - keeps the DSN out of logs/tracebacks
        return (
            f"WorkerConfig(environment={self.environment!r}, worker_jobs={self.worker_jobs!r}, "
            f"poll_interval_s={self.poll_interval_s}, lease_s={self.lease_s}, "
            f"heartbeat_s={self.heartbeat_s}, max_attempts={self.max_attempts}, "
            f"tenant_batch={self.tenant_batch}, max_inflight_sends={self.max_inflight_sends}, "
            f"db_pool_max={self.db_pool_max})"
        )

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "WorkerConfig":
        environ = dict(os.environ if environ is None else environ)

        raw_url = (environ.get(DATABASE_URL_ENV) or "").strip()
        if not raw_url:
            raise ConfigError(
                f"{DATABASE_URL_ENV} is required for the worker. Provide the tenant application "
                "database DSN (the app_backend login), not a dashboard or platform DSN."
            )
        user = (_database_user(raw_url) or "").lower().split(".")[0]
        if user in FORBIDDEN_DB_USERS:
            raise ConfigError(
                f"{DATABASE_URL_ENV} must use the dedicated app_backend role, not a privileged "
                f"or service_role login (got {user!r})."
            )

        environment = _worker_environment_guard(environ, raw_url)

        return cls(
            database_url=raw_url,
            environment=environment,
            worker_jobs=_job_selection(environ),
            poll_interval_s=_bounded_int(environ, POLL_INTERVAL_ENV, _DEFAULT_POLL_INTERVAL_S, 1, None),
            lease_s=_bounded_int(environ, LEASE_ENV, 60, MINIMUM_LEASE_S, 3600),
            heartbeat_s=_bounded_int(environ, HEARTBEAT_ENV, 10, 1, 3600),
            max_attempts=_bounded_int(environ, MAX_ATTEMPTS_ENV, 5, 1, 100),
            tenant_batch=_bounded_int(environ, TENANT_BATCH_ENV, 10, 1, 1000),
            max_inflight_sends=_bounded_int(environ, MAX_INFLIGHT_SENDS_ENV, 10, 1, 1000),
            db_pool_max=_bounded_int(environ, DB_POOL_MAX_ENV, 2, 1, 50),
        )