"""Worker entry point: ``python -m platform_admin.worker``.

Startup validates configuration, proves the database connection is the expected
``app_backend`` role (enforced inside ``saas.db.connect``), and refuses to run when the
application database is missing required schema (``platform_admin.config.REQUIRED_SCHEMA``).
A running worker logs a heartbeat per cycle and stops cleanly on SIGTERM/SIGINT.

Exit codes: 0 = clean shutdown; 2 = configuration error; 3 = database/schema error.

S6-2.1 (F-02): ``j3_fifo`` requires an outbound provider. No real adapter is authorised in this
build (:func:`build_provider` returns ``None``), so selecting ``j3_fifo`` is refused at startup with
exit code 2 before any database work: the worker can never claim without a usable provider.
"""

from __future__ import annotations

import logging
import signal

from platform_admin.config import ConfigError, missing_schema_objects
from saas.db import connect

from .config import WorkerConfig, default_worker_id
from .loop import WorkerLoop

WORKER_LOGGER = "platform_admin.worker"


def _configure_logging() -> None:
    # Structured messages only: ids, codes, durations. The config module's __repr__ and
    # the loop's log calls never include the DSN or any credential.
    # JSON lines with redaction (LOG_FORMAT=text keeps the old format); optional Loki/tracing.
    from platform_admin import observability  # noqa: PLC0415

    observability.configure()


def verify_worker_schema(config: WorkerConfig) -> None:
    """Connect as ``app_backend`` (role is enforced there) and prove the schema exists.

    Raises :class:`ConfigError` when required tables/columns are missing, or the
    ``RuntimeError`` / ``OperationalError`` from ``saas.db.connect`` when the role is unsafe
    or the database is unreachable.
    """
    conn = connect(config.database_url)
    try:
        missing = missing_schema_objects(conn)
    finally:
        conn.close()
    if missing:
        raise ConfigError(
            "The application database is missing required schema: "
            + ", ".join(missing)
            + ". Apply the pending migrations before starting the worker."
        )


#: Migration 0052 functions J7 calls (S6-11).
ALERT_FUNCTIONS = (
    "app.raise_operational_alert(text,text,text,boolean)",
    "app.clear_operational_alert(text,text,boolean)",
    "app.operational_alerts_due(integer)",
    "app.mark_operational_alert_notified(uuid,smallint)",
    "app.record_worker_heartbeat(text)",
)


def verify_alert_schema(config: WorkerConfig) -> None:
    """J7 needs migration 0052: every alert function must exist and be executable by app_backend."""
    conn = connect(config.database_url)
    try:
        with conn.cursor() as cursor:
            missing = []
            for signature in ALERT_FUNCTIONS:
                cursor.execute(
                    "select to_regprocedure(%s) is not null "
                    "and has_function_privilege(to_regprocedure(%s), 'EXECUTE')",
                    (signature, signature),
                )
                if not cursor.fetchone()[0]:
                    missing.append(signature)
    finally:
        conn.close()
    if missing:
        raise ConfigError("j7_diagnostics needs migration 0052; missing or not executable: " + ", ".join(missing))


def build_provider(config: WorkerConfig):
    """The outbound provider for this build. No Meta adapter is authorised yet: ``None``."""
    del config
    return None


def build_bot_provider(environ=None):
    """J8 (D-11): the AI provider evaluations run with, from OPENAI_API_KEY / OPENAI_MODEL
    (the same variables the web app reads). Missing key: ConfigError, never a silent skip."""
    import os  # noqa: PLC0415

    from saas.bot import OpenAIChatProvider  # noqa: PLC0415

    env = os.environ if environ is None else environ
    key = (env.get("OPENAI_API_KEY") or "").strip()
    if not key:
        raise ConfigError("j8_evaluations needs OPENAI_API_KEY (the AI key evaluations run with).")
    model = (env.get("OPENAI_MODEL") or "gpt-4o-mini").strip() or "gpt-4o-mini"
    return OpenAIChatProvider(key, model)


#: Migration 0053 columns J8 needs (D-11 queue).
EVALUATION_COLUMNS = ("status", "repeats", "rerun_keys", "started_at", "worker_id")


def verify_evaluation_schema(config: WorkerConfig) -> None:
    """J8 needs migration 0053 with the evaluation queue columns."""
    conn = connect(config.database_url)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "select column_name from information_schema.columns where table_schema = 'public' "
                "and table_name = 'bot_evaluations' and column_name = any(%s)",
                (list(EVALUATION_COLUMNS),),
            )
            present = {row[0] for row in cursor.fetchall()}
    finally:
        conn.close()
    missing = [c for c in EVALUATION_COLUMNS if c not in present]
    if missing:
        raise ConfigError("j8_evaluations needs migration 0053; missing bot_evaluations columns: "
                          + ", ".join(missing))


def _install_signal_handlers(loop: WorkerLoop) -> None:
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(signum, lambda *_args: loop.request_shutdown())
        except (ValueError, OSError):
            # Not the main thread (tests), or a platform without these signals.
            pass


def main(argv: list[str] | None = None) -> int:
    del argv  # reserved for future flags
    _configure_logging()
    logger = logging.getLogger(WORKER_LOGGER)

    try:
        config = WorkerConfig.from_env()
    except ConfigError as error:
        logger.error("worker_startup code=CONFIG_ERROR %s", error)
        return 2

    worker_id = default_worker_id()
    jobs = ",".join(config.worker_jobs) or "none"
    logger.info("worker_startup code=STARTING worker_id=%s jobs=%s", worker_id, jobs)

    provider = build_provider(config)
    if "j3_fifo" in config.worker_jobs and provider is None:
        logger.error(
            "worker_startup code=CONFIG_ERROR worker_id=%s j3_fifo requires an outbound provider "
            "and none is available in this build",
            worker_id,
        )
        return 2

    bot_provider = None
    if "j8_evaluations" in config.worker_jobs:
        try:
            bot_provider = build_bot_provider()
        except ConfigError as error:
            logger.error("worker_startup code=CONFIG_ERROR worker_id=%s %s", worker_id, error)
            return 2

    lead_provider = None
    if "j9_leads" in config.worker_jobs:
        from saas import lead_qualification  # noqa: PLC0415

        if lead_qualification.globally_enabled():
            try:
                lead_provider = lead_qualification.build_provider()
            except ValueError as error:
                logger.error("worker_startup code=CONFIG_ERROR worker_id=%s j9_leads %s", worker_id, error)
                return 2
        else:
            logger.info("worker_startup code=J9_IDLE worker_id=%s LEAD_QUALIFICATION_ENABLED is off", worker_id)

    try:
        verify_worker_schema(config)
        if "j8_evaluations" in config.worker_jobs:
            verify_evaluation_schema(config)
    except ConfigError as error:
        logger.error("worker_startup code=SCHEMA_ERROR worker_id=%s %s", worker_id, error)
        return 3
    except Exception as error:  # noqa: BLE001 - any DB/role failure must be fatal at startup
        logger.error("worker_startup code=DB_ERROR worker_id=%s %s", worker_id, error)
        return 3

    alerts = None
    if "j7_diagnostics" in config.worker_jobs:
        from .alerts import AlertChannelConfig, Alerts, build_channels  # noqa: PLC0415

        try:
            channels = build_channels(AlertChannelConfig.from_env())
        except ConfigError as error:  # environment / channel configuration
            logger.error("worker_startup code=CONFIG_ERROR worker_id=%s %s", worker_id, error)
            return 2
        try:
            verify_alert_schema(config)
        except ConfigError as error:  # migration 0052 missing: schema, as verify_worker_schema (srg W-3)
            logger.error("worker_startup code=SCHEMA_ERROR worker_id=%s %s", worker_id, error)
            return 3
        except Exception as error:  # noqa: BLE001
            logger.error("worker_startup code=DB_ERROR worker_id=%s %s", worker_id, type(error).__name__)
            return 3
        logger.info("worker_startup code=J7 worker_id=%s channels=%s", worker_id,
                    ",".join(c.name for c in channels) or "none")
        alerts = Alerts(config.database_url, worker_id=worker_id, channels=channels,
                        heartbeat_s=config.heartbeat_s)

    try:
        loop = WorkerLoop(config, worker_id=worker_id, provider=provider, alerts=alerts,
                          bot_provider=bot_provider, lead_provider=lead_provider)
    except ConfigError as error:
        logger.error("worker_startup code=CONFIG_ERROR worker_id=%s %s", worker_id, error)
        return 2
    _install_signal_handlers(loop)
    logger.info("worker_startup code=READY worker_id=%s", worker_id)

    loop.run_forever()
    logger.info("worker_shutdown code=STOPPED worker_id=%s", worker_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())