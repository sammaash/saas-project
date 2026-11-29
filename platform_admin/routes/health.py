"""Worker heartbeat health endpoint (S6-11, OD-QW3-3).

``GET /health/worker`` is unauthenticated so an external uptime monitor can poll it. It returns
``200 ok`` while the newest worker heartbeat is at most ``STALE_AFTER_S`` old, and ``503 stale``
otherwise (no heartbeat, a stale one, or the database unreachable). The body is one word: no
worker ids, ages, hosts or errors. The result is cached briefly so the endpoint cannot be used to
load the database.

Railway health checks gate deployments only; this endpoint is NOT the web service's deploy health
check (a dead worker must not block web deploys).
"""

from __future__ import annotations

import logging
import threading
import time

from flask import Blueprint, Response

from saas.db import connect

from ..authz import context

logger = logging.getLogger(__name__)

health_bp = Blueprint("health", __name__)

STALE_AFTER_S = 5 * 60
CACHE_S = 15.0

_lock = threading.Lock()
_cache: dict[str, float | bool] = {"at": float("-inf"), "ok": False}


def _heartbeat_fresh(url: str | None) -> bool:
    conn = connect(url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("select app.worker_heartbeat_age_s()")
            age = cursor.fetchone()[0]
        conn.rollback()
    finally:
        conn.close()
    return age is not None and float(age) <= STALE_AFTER_S


def worker_is_healthy(now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    with _lock:
        if now - float(_cache["at"]) < CACHE_S:
            return bool(_cache["ok"])
        try:
            ok = _heartbeat_fresh(context().settings.app_database_url)
        except Exception as error:  # noqa: BLE001 - unhealthy, never an error page
            logger.warning("health_worker code=CHECK_FAILED error=%s", type(error).__name__)
            ok = False
        _cache.update(at=now, ok=ok)
        return ok


def reset_cache() -> None:
    with _lock:
        _cache.update(at=float("-inf"), ok=False)


@health_bp.get("/health/worker")
def worker_health():
    if worker_is_healthy():
        return Response("ok", status=200, mimetype="text/plain")
    return Response("stale", status=503, mimetype="text/plain")
