"""PERFORMANCE AUDIT (T1026 r4): staging load test for the tenant portal. Standard library only.

Simulates the T1025 capacity target: N browsers with the inbox open (each polling
``/inbox/updates`` like ``inbox.js`` does) plus a steady stream of page navigations, and reports
p50 / p75 / p95 / max latency, error rate and (optionally) the database connection count while it
runs. Read-only: it sends GET requests only and never posts a form.

It is meant for STAGING. It refuses any host that is not loopback unless ``--confirm-host`` repeats
the exact host name, and it never runs against a host containing "production" or the known
production deployment name.

    LOADTEST_COOKIE='session=<value copied from a logged-in staging browser>' \\
    python scripts/perf_audit/load_test.py \\
        --base-url https://<staging-host> --confirm-host <staging-host> \\
        --tenant <tenant-uuid> --inboxes 100 --nav-rps 20 --duration 120 \\
        [--db-url postgresql://readonly@host/db]   # samples pg_stat_activity through psql

Pass / fail (exit code 0 / 1), from docs/performance/05_PERFORMANCE_TARGETS.md:
    page p95 <= 600 ms, poll p95 <= 30 ms + --network-allowance-ms, errors < 0.5 %,
    and, with --db-url and --max-connections, peak connections <= 70 % of that limit.

Run it once per configuration and keep the JSON (``--json``):
    GUNICORN_THREADS=1 DB_POOL_MAX_IDLE=0   (the pre-T1026 model, the baseline)
    GUNICORN_THREADS=4 DB_POOL_MAX_IDLE=0   (threads without reuse: an UNSAFE comparison
                                             configuration, measured to show why it must not be
                                             used; it is NOT the default. The shipped default is
                                             GUNICORN_THREADS=1 DB_POOL_MAX_IDLE=0)
    GUNICORN_THREADS=4 DB_POOL_MAX_IDLE=2   (threads + connection reuse)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

LOOPBACK = ("127.0.0.1", "localhost", "::1")
FORBIDDEN_MARKERS = ("production", "saas-project-production")
PAGE_P95_MS = 600.0
POLL_P95_MS = 30.0
MAX_ERROR_RATE = 0.005
CONNECTION_BUDGET = 0.70


def check_target(base_url: str, confirm_host: str | None) -> str:
    """Return the host, or stop: staging/loopback only, and never a production-looking name."""
    host = (urlsplit(base_url).hostname or "").lower()
    if not host:
        raise SystemExit("refusing to run: --base-url has no host")
    if any(marker in host for marker in FORBIDDEN_MARKERS):
        raise SystemExit(f"refusing to run: {host} looks like production")
    if host not in LOOPBACK and (confirm_host or "").lower() != host:
        raise SystemExit(f"refusing to run: repeat the host with --confirm-host {host}")
    return host


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(pct / 100 * len(ordered)) - 1))]  # nearest rank


class Recorder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.samples: dict[str, list[float]] = {"page": [], "poll": []}
        self.errors: dict[str, int] = {"page": 0, "poll": 0}
        self.statuses: dict[int, int] = {}

    def add(self, kind: str, milliseconds: float, status: int) -> None:
        with self._lock:
            self.samples[kind].append(milliseconds)
            self.statuses[status] = self.statuses.get(status, 0) + 1
            if status == 0 or status >= 400:
                self.errors[kind] += 1


def fetch(url: str, cookie: str, timeout: float) -> tuple[float, int]:
    request = urllib.request.Request(url, headers={
        "Cookie": cookie, "Accept-Encoding": "gzip", "User-Agent": "samma-load-test/1"})
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - checked host
            response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
    except Exception:  # noqa: BLE001 - timeouts and connection errors count as failures
        status = 0
    return (time.perf_counter() - started) * 1000, status


def inbox_poller(base: str, tenant: str, cookie: str, stop: threading.Event, recorder: Recorder,
                 timeout: float, interval: float, offset: float) -> None:
    """One open inbox: the page once, then the poll every ``interval`` seconds."""
    if stop.wait(offset):
        return
    recorder.add("page", *fetch(f"{base}/t/{tenant}/inbox", cookie, timeout))
    while not stop.wait(interval):
        recorder.add("poll", *fetch(f"{base}/t/{tenant}/inbox/updates", cookie, timeout))


def navigator(base: str, tenant: str, cookie: str, stop: threading.Event, recorder: Recorder,
              timeout: float, rate: float, paths: list[str]) -> None:
    """Page navigations at ``rate`` per second, round-robin over ``paths``, each in its own thread."""
    index = 0
    period = 1.0 / rate
    next_at = time.perf_counter()
    while not stop.is_set():
        path = paths[index % len(paths)]
        index += 1
        threading.Thread(
            target=lambda p=path: recorder.add("page", *fetch(f"{base}/t/{tenant}{p}", cookie, timeout)),
            daemon=True).start()
        next_at += period
        stop.wait(max(0.0, next_at - time.perf_counter()))


def sample_connections(db_url: str, stop: threading.Event, out: list[int]) -> None:
    while not stop.wait(2.0):
        try:
            value = subprocess.run(
                ["psql", db_url, "-Atc",
                 "select count(*) from pg_stat_activity where datname = current_database()"],
                capture_output=True, text=True, timeout=10, check=True).stdout.strip()
            out.append(int(value))
        except Exception:  # noqa: BLE001 - sampling must never stop the test
            pass


def summarise(recorder: Recorder, connections: list[int], args) -> dict:
    result: dict = {"config": {"inboxes": args.inboxes, "nav_rps": args.nav_rps,
                               "duration_s": args.duration, "poll_interval_s": args.poll_interval}}
    for kind in ("page", "poll"):
        values = recorder.samples[kind]
        result[kind] = {
            "requests": len(values), "errors": recorder.errors[kind],
            "p50_ms": round(percentile(values, 50), 1), "p75_ms": round(percentile(values, 75), 1),
            "p95_ms": round(percentile(values, 95), 1), "max_ms": round(max(values, default=0.0), 1)}
    total = sum(len(v) for v in recorder.samples.values())
    errors = sum(recorder.errors.values())
    result["error_rate"] = round(errors / total, 5) if total else 1.0
    result["statuses"] = {str(k): v for k, v in sorted(recorder.statuses.items())}
    if connections:
        result["db_connections"] = {"peak": max(connections), "samples": len(connections)}
    checks = {
        "requests were made": total > 0,
        f"page p95 <= {PAGE_P95_MS:.0f} ms": result["page"]["p95_ms"] <= PAGE_P95_MS,
        f"poll p95 <= {POLL_P95_MS + args.network_allowance_ms:.0f} ms":
            result["poll"]["p95_ms"] <= POLL_P95_MS + args.network_allowance_ms,
        f"error rate < {MAX_ERROR_RATE:.1%}": result["error_rate"] < MAX_ERROR_RATE,
    }
    if connections and args.max_connections:
        budget = int(args.max_connections * CONNECTION_BUDGET)
        checks[f"peak DB connections <= {budget} (70% of {args.max_connections})"] = \
            max(connections) <= budget
    result["checks"] = checks
    result["passed"] = all(checks.values())
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--confirm-host")
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--inboxes", type=int, default=100)
    parser.add_argument("--nav-rps", type=float, default=20.0)
    parser.add_argument("--duration", type=float, default=120.0)
    parser.add_argument("--poll-interval", type=float, default=3.0)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--network-allowance-ms", type=float, default=0.0,
                        help="round-trip time between this machine and staging, added to the poll target")
    parser.add_argument("--paths", default="/inbox,/catalogue,/quotations,/enquiries")
    parser.add_argument("--db-url", help="read-only DSN; samples pg_stat_activity with psql")
    parser.add_argument("--max-connections", type=int, help="Postgres/pooler connection limit")
    parser.add_argument("--json")
    args = parser.parse_args(argv)
    check_target(args.base_url, args.confirm_host)
    cookie = os.environ.get("LOADTEST_COOKIE", "")
    if not cookie:
        raise SystemExit("refusing to run: set LOADTEST_COOKIE to a logged-in staging session cookie")
    base = args.base_url.rstrip("/")
    status = fetch(f"{base}/t/{args.tenant}/inbox", cookie, args.timeout)[1]
    if status != 200:
        raise SystemExit(f"refusing to run: the inbox answered {status} (is the cookie still valid?)")

    recorder, stop, connections = Recorder(), threading.Event(), []
    threads = [threading.Thread(
        target=inbox_poller, daemon=True,
        args=(base, args.tenant, cookie, stop, recorder, args.timeout, args.poll_interval,
              args.poll_interval * i / max(1, args.inboxes))) for i in range(args.inboxes)]
    if args.nav_rps > 0:
        threads.append(threading.Thread(
            target=navigator, daemon=True,
            args=(base, args.tenant, cookie, stop, recorder, args.timeout, args.nav_rps,
                  [p for p in args.paths.split(",") if p])))
    if args.db_url:
        threads.append(threading.Thread(target=sample_connections, daemon=True,
                                        args=(args.db_url, stop, connections)))
    for thread in threads:
        thread.start()
    time.sleep(args.duration)
    stop.set()
    for thread in threads:
        thread.join(timeout=args.timeout + 5)
    time.sleep(min(2.0, args.timeout))  # let in-flight navigations finish
    result = summarise(recorder, connections, args)
    print(json.dumps(result, indent=2))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
