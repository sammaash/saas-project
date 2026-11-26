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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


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


def build_provider(config: WorkerConfig):
    """The outbound provider for this build. No Meta adapter is authorised yet: ``None``."""
    del config
    return None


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

    try:
        verify_worker_schema(config)
    except ConfigError as error:
        logger.error("worker_startup code=SCHEMA_ERROR worker_id=%s %s", worker_id, error)
        return 3
    except Exception as error:  # noqa: BLE001 - any DB/role failure must be fatal at startup
        logger.error("worker_startup code=DB_ERROR worker_id=%s %s", worker_id, error)
        return 3

    try:
        loop = WorkerLoop(config, worker_id=worker_id, provider=provider)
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