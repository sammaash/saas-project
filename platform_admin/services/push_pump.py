"""The phone-notification sender: a small background loop inside the web process (T1105).

Same shape as ``automation_pump``: started by the production entry point (``railway_app``) only,
never by ``create_app`` (tests and local tools). Every gunicorn worker starts one loop. That is safe:
a notice is CLAIMED by inserting its ``push_deliveries`` row (primary key tenant + device + event key)
before anything is sent, so two loops can never send the same notice to the same device; a retry is
claimed with ``for update skip locked``.

One pass costs ONE small statement when nothing is enabled (``app.push_active_tenants()``: tenant ids
only) and nothing else. For each tenant with an active device:

1. transaction A: read the enabled devices (member still active, business active), the open items
   (``attention.push_candidates``: the step 1 rules, the only source) and the recent takeovers, claim
   what is new for each device, record what is too old, and claim due retries. Commit.
2. transaction B (short): re-read the open items and the devices; an item resolved in the meantime
   is not sent, a removed member or suspended business is not sent to. Commit.
3. NO transaction open: send, with short timeouts, one device at a time. A failing device or tenant
   never stops the others.
4. transaction C: record each outcome (sent, retry with a growing wait at most 3 times, failed, or the
   device disabled on a 404/410) and run a bounded clean-up of old delivery rows.

Nothing here is called from the WhatsApp webhook, the reply path or a page request.
"""

from __future__ import annotations

import logging
import random
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import attention, web_push
from .web_push import FAILED, GONE, OK, TEMPORARY, Sender

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 25.0
JITTER_SECONDS = 5.0
ERROR_SECONDS = 120.0
ABSENT_SECONDS = 300.0       # migration 0078 not applied: look again every five minutes

MAX_SEPARATE = 3             # separate notices per device per run, then one summary
MAX_DEVICES = 500            # per tenant per run
MAX_RETRIES_PER_RUN = 50
KEEP_DAYS = 2
CLEANUP_BATCH = 200
CLAIM_LOST_MINUTES = 10      # a claim nobody finished is never re-sent (at most once)

_started: dict[str, threading.Thread] = {}
_lock = threading.Lock()
_absent_logged = [False]


def enabled(settings: Settings) -> bool:
    return web_push.vapid_state(settings).ok


class Absent(Exception):
    """Migration 0078 is not applied."""


def active_tenants(settings: Settings) -> list[str]:
    """Tenant ids with an enabled device (the 0078 definer function; ids only). ONE statement."""
    from saas.db import connect  # noqa: PLC0415

    conn = connect(settings.app_database_url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("select * from app.push_active_tenants()")
            rows = [str(r[0]) for r in cursor.fetchall() if r[0] is not None]
        conn.commit()
        return rows
    except Exception as error:  # noqa: BLE001
        conn.rollback()
        if getattr(error, "sqlstate", None) in ("42P01", "42883", "42703"):
            raise Absent from error
        raise
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------ one tenant
_DEVICES_SQL = (
    "select d.id, d.user_id, d.endpoint, d.p256dh, d.auth, d.choices, d.failure_count, t.name "
    "from public.push_devices d "
    "join public.tenant_users tu on tu.tenant_id = d.tenant_id and tu.user_id = d.user_id "
    "and tu.status = 'active' "
    "join public.tenants t on t.id = d.tenant_id and t.status = 'active' "
    "where d.tenant_id = app.current_tenant_id() and not d.disabled%s "
    "order by d.created_at, d.id limit %s")


def _read_devices(cursor: Any, only: list[str] | None = None) -> dict[str, dict[str, Any]]:
    if only is None:
        cursor.execute(_DEVICES_SQL % ("", MAX_DEVICES))
    else:
        cursor.execute(_DEVICES_SQL % (" and d.id = any(%s::uuid[])", MAX_DEVICES), (only,))
    devices = {}
    for did, user, endpoint, p256dh, auth, choices, failures, name in cursor.fetchall():
        devices[str(did)] = {"id": str(did), "user_id": str(user), "endpoint": endpoint, "p256dh": p256dh,
                             "auth": auth, "choices": web_push.normalise_choices(choices),
                             "failures": int(failures), "business": str(name or "")}
    return devices


def _wants(device: dict[str, Any], entry: dict[str, Any]) -> bool:
    if entry["kind"] == "handover":
        return bool(device["choices"]["handover"]) and entry["actor"] != device["user_id"]
    group = web_push.choice_for_kind(entry["kind"])
    return bool(group) and bool(device["choices"].get(group))


def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def _is_old(entry: dict[str, Any], now: datetime) -> bool:
    at = _aware(entry.get("at"))
    return at is not None and now - at > timedelta(minutes=web_push.MAX_AGE_MINUTES)


def _claim(cursor: Any, device_id: str, keys: list[str], status: str) -> list[str]:
    """Insert delivery rows for new keys; only the keys THIS loop inserted are returned."""
    if not keys:
        return []
    cursor.execute(
        "insert into public.push_deliveries (tenant_id, device_id, event_key, status, attempts) "
        "select app.current_tenant_id(), %s, k, %s, %s from unnest(%s::text[]) as k "
        "on conflict (tenant_id, device_id, event_key) do nothing returning event_key",
        (device_id, status, 1 if status == "claimed" else 0, keys))
    return [r[0] for r in cursor.fetchall()]


def _claim_retries(cursor: Any) -> list[tuple[str, str, int]]:
    cursor.execute(
        "update public.push_deliveries p set status = 'claimed', attempts = p.attempts + 1, "
        "updated_at = now() where (p.tenant_id, p.device_id, p.event_key) in ("
        "select q.tenant_id, q.device_id, q.event_key from public.push_deliveries q "
        "where q.tenant_id = app.current_tenant_id() and q.status = 'retry' and q.next_attempt_at <= now() "
        "order by q.next_attempt_at limit %s for update skip locked) "
        "returning p.device_id, p.event_key, p.attempts", (MAX_RETRIES_PER_RUN,))
    return [(str(d), k, int(a)) for d, k, a in cursor.fetchall()]


def _set_status(cursor: Any, device_id: str, key: str, status: str, *, wait: int | None = None) -> None:
    cursor.execute(
        "update public.push_deliveries set status = %s, updated_at = now(), next_attempt_at = "
        "case when %s::int is null then null else now() + make_interval(secs => %s::int) end "
        "where tenant_id = app.current_tenant_id() and device_id = %s and event_key = %s",
        (status, wait, wait, device_id, key))


def _plan(settings: Settings, tenant_id: str, now: datetime) -> dict[str, Any]:
    """Transaction A. Returns the work: ``jobs`` = [(device, entry, attempts)] to send separately and
    ``summaries`` = [(device, [(entry, attempts), ...])]: the items beyond the third of a device are
    CLAIMED like any other (so they can be revalidated and retried) and sent as one summary."""
    jobs: list[tuple[dict[str, Any], dict[str, Any], int]] = []
    summaries: list[tuple[dict[str, Any], list[tuple[dict[str, Any], int]]]] = []
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        devices = _read_devices(cursor)
        if not devices:
            return {"jobs": jobs, "summaries": summaries, "devices": 0}
        lead_on = web_push._lead_on(settings, tenant_id, cursor)  # noqa: SLF001
        entries = attention.push_candidates(cursor, lead_on=lead_on) + web_push.recent_takeovers(cursor)
        by_key = {e["key"]: e for e in entries}
        per_device: dict[str, list[tuple[dict[str, Any], int]]] = {d: [] for d in devices}
        for device in devices.values():
            wanted = [e for e in entries if _wants(device, e)]
            old = [e["key"] for e in wanted if _is_old(e, now)]
            fresh = [e for e in wanted if not _is_old(e, now)]
            _claim(cursor, device["id"], old, "old")                       # recorded, not sent
            won = set(_claim(cursor, device["id"], [e["key"] for e in fresh], "claimed"))
            per_device[device["id"]] += [(e, 1) for e in fresh if e["key"] in won]
        for device_id, key, attempts in _claim_retries(cursor):
            device, entry = devices.get(device_id), by_key.get(key)
            if device is None or entry is None or not _wants(device, entry):
                _set_status(cursor, device_id, key, "resolved")             # gone, off, or no longer open
                continue
            per_device[device_id].append((entry, attempts))
        floor = datetime.min.replace(tzinfo=timezone.utc)
        for device_id, items in per_device.items():
            items.sort(key=lambda it: _aware(it[0].get("at")) or floor, reverse=True)
            jobs += [(devices[device_id], e, n) for e, n in items[:MAX_SEPARATE]]
            if items[MAX_SEPARATE:]:
                summaries.append((devices[device_id], items[MAX_SEPARATE:]))
        return {"jobs": jobs, "summaries": summaries, "devices": len(devices)}


def _revalidate(settings: Settings, tenant_id: str, plan: dict[str, Any]) -> dict[str, Any]:
    """Transaction B: drop what was resolved or what no longer may be sent just before sending.
    A summary keeps only the items that are still open and still wanted; with none left it is dropped,
    with one left it becomes an ordinary notice."""
    if not plan["jobs"] and not plan["summaries"]:
        return plan
    ids = list({d["id"] for d, _e, _a in plan["jobs"]} | {d["id"] for d, _items in plan["summaries"]})
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        live = _read_devices(cursor, ids)
        lead_on = web_push._lead_on(settings, tenant_id, cursor)  # noqa: SLF001
        keys = {e["key"] for e in attention.push_candidates(cursor, lead_on=lead_on)}
        keys |= {e["key"] for e in web_push.recent_takeovers(cursor)}

        def still_valid(device: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any] | None:
            current = live.get(device["id"])
            if current is None:
                _set_status(cursor, device["id"], entry["key"], "skipped")  # member removed / business off
                return None
            if entry["key"] not in keys or not _wants(current, entry):
                _set_status(cursor, device["id"], entry["key"], "resolved")  # resolved before sending
                return None
            return current

        jobs = []
        for device, entry, attempts in plan["jobs"]:
            current = still_valid(device, entry)
            if current is not None:
                jobs.append((current, entry, attempts))
        summaries = []
        for device, items in plan["summaries"]:
            kept = [(e, n) for e, n in items if still_valid(device, e) is not None]
            current = live.get(device["id"])
            if len(kept) == 1:
                jobs.append((current, kept[0][0], kept[0][1]))
            elif kept:
                summaries.append((current, kept))
    return {"jobs": jobs, "summaries": summaries, "devices": plan["devices"]}


def _record(settings: Settings, tenant_id: str, device: dict[str, Any],
            items: list[tuple[str, int]], outcome: str) -> None:
    """Transaction C for one send (one notice, or one summary covering several items): every item's
    delivery row and the device's health."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if outcome == OK:
            for key, _attempts in items:
                _set_status(cursor, device["id"], key, "sent")
            cursor.execute(
                "update public.push_devices set last_success_at = now(), failure_count = 0, "
                "updated_at = now() where tenant_id = app.current_tenant_id() and id = %s", (device["id"],))
            return
        if outcome == GONE:
            for key, _attempts in items:
                _set_status(cursor, device["id"], key, "failed")
            cursor.execute(
                "update public.push_devices set disabled = true, disabled_reason = 'gone', "
                "updated_at = now() where tenant_id = app.current_tenant_id() and id = %s", (device["id"],))
            return
        any_retry = False
        for key, attempts in items:
            if outcome == TEMPORARY and attempts <= len(web_push.RETRY_WAITS):
                any_retry = True
                _set_status(cursor, device["id"], key, "retry", wait=web_push.RETRY_WAITS[attempts - 1])
            else:
                _set_status(cursor, device["id"], key, "failed")
        if not any_retry:
            cursor.execute(
                "update public.push_devices set failure_count = failure_count + 1, "
                "disabled = (failure_count + 1 >= %s), disabled_reason = case when failure_count + 1 >= %s "
                "then 'failing' else disabled_reason end, updated_at = now() "
                "where tenant_id = app.current_tenant_id() and id = %s",
                (web_push.FAILURES_BEFORE_DISABLE, web_push.FAILURES_BEFORE_DISABLE, device["id"]))


def _cleanup(settings: Settings, tenant_id: str) -> None:
    """Bounded: old delivery rows go, and a claim nobody finished is closed without a re-send."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.push_deliveries set status = 'lost', updated_at = now() "
            "where tenant_id = app.current_tenant_id() and status = 'claimed' "
            "and updated_at < now() - make_interval(mins => %s)", (CLAIM_LOST_MINUTES,))
        cursor.execute(
            "delete from public.push_deliveries where tenant_id = app.current_tenant_id() and ctid in ("
            "select ctid from public.push_deliveries where tenant_id = app.current_tenant_id() "
            "and created_at < now() - make_interval(days => %s) limit %s)", (KEEP_DAYS, CLEANUP_BATCH))


def process_tenant(settings: Settings, tenant_id: str, *, sender: Sender | None = None,
                   now: datetime | None = None) -> dict[str, int]:
    """One pass for one tenant. Returns counts ``{"sent", "failed", "devices"}``."""
    now = now or datetime.now(timezone.utc)
    plan = _revalidate(settings, tenant_id, _plan(settings, tenant_id, now))
    sent = failed = 0
    # --- no database transaction is open from here until each outcome is recorded ---
    for device, entry, attempts in plan["jobs"]:
        payload = (web_push.notice_payload(
            tenant_id=tenant_id, device_id=device["id"], business_name=device["business"],
            kind=entry["kind"], conversation_id=entry["conversation_id"], name=entry["name"]))
        outcome = web_push.send_payload(settings, device, payload, sender)
        _safe_record(settings, tenant_id, device, [(entry["key"], attempts)], outcome)
        sent, failed = (sent + 1, failed) if outcome == OK else (sent, failed + 1)
    for device, items in plan["summaries"]:
        payload = web_push.summary_payload(tenant_id=tenant_id, device_id=device["id"],
                                           business_name=device["business"], count=len(items))
        outcome = web_push.send_payload(settings, device, payload, sender)
        _safe_record(settings, tenant_id, device, [(e["key"], n) for e, n in items], outcome)
        sent, failed = (sent + 1, failed) if outcome == OK else (sent, failed + 1)
    try:
        _cleanup(settings, tenant_id)
    except Exception as error:  # noqa: BLE001
        logger.warning("push: clean-up failed error=%s", type(error).__name__)
    return {"sent": sent, "failed": failed, "devices": plan["devices"]}


def _safe_record(settings: Settings, tenant_id: str, device: dict[str, Any],
                 items: list[tuple[str, int]], outcome: str) -> None:
    try:
        _record(settings, tenant_id, device, items, outcome)
    except Exception as error:  # noqa: BLE001 - the notice was handled; the row stays 'claimed' (never re-sent)
        logger.warning("push: could not record an outcome error=%s", type(error).__name__)


# ------------------------------------------------------------------------------------------ the loop
def run_once(settings: Settings, *, sender: Sender | None = None,
             now: datetime | None = None) -> list[dict[str, Any]]:
    """One pass over the tenants that have an enabled device. With none: one statement, and nothing
    per tenant. Raises ``Absent`` when migration 0078 is not applied."""
    if not enabled(settings):
        return []
    results: list[dict[str, Any]] = []
    for tenant_id in active_tenants(settings):
        try:
            results.append(process_tenant(settings, tenant_id, sender=sender, now=now))
        except Exception as error:  # noqa: BLE001 - one tenant never stops the others
            logger.error("push: pass failed tenant=%s error=%s", tenant_id, type(error).__name__)
            results.append({"sent": 0, "failed": 0, "devices": 0, "error": 1})
    return results


def next_delay(results: list[dict[str, Any]]) -> float:
    if any(r.get("error") for r in results):
        return ERROR_SECONDS
    return INTERVAL_SECONDS + random.uniform(0, JITTER_SECONDS)


def run_forever(settings: Settings, stop: threading.Event) -> None:
    logger.warning("Phone notification sender started")
    while not stop.is_set():
        try:
            delay = next_delay(run_once(settings))
        except Absent:
            if not _absent_logged[0]:
                _absent_logged[0] = True
                logger.warning("Phone notifications: migration 0078 is not applied; waiting")
            delay = ABSENT_SECONDS
        except Exception as error:  # noqa: BLE001 - e.g. database unavailable
            logger.error("Phone notification pass failed error=%s", type(error).__name__)
            delay = ERROR_SECONDS
        stop.wait(delay)


def start(settings: Settings) -> threading.Thread | None:
    """Start the loop once per process, only when the three VAPID variables are present and valid."""
    if not enabled(settings):
        return None
    with _lock:
        thread = _started.get("sender")
        if thread is not None and thread.is_alive():
            return thread
        stop = threading.Event()
        thread = threading.Thread(target=run_forever, args=(settings, stop),
                                  name="push-sender", daemon=True)
        thread.stop_event = stop  # type: ignore[attr-defined]
        thread.start()
        _started["sender"] = thread
        return thread
