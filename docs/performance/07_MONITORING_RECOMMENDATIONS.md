# 7. Monitoring recommendations (Samma Development Dashboard)

Principle: reuse what exists. `platform_admin/observability.py` already gives JSON logs with request id,
correlation id, tenant, status and `duration_ms` per request, optional Loki shipping and OpenTelemetry. Add
**four cheap counters** and **one first-party beacon**, store aggregates (no content, no PII), and show them
on the dev dashboard.

## 7.1 Signals to collect

| Signal | How (minimal) | Why / detects |
|---|---|---|
| Request duration by route template, status class | already logged (`duration_ms`); aggregate p50/p95/p99 per endpoint (`request.endpoint`, not the URL with ids) | Regressions on any page; slow-page leaderboard |
| DB connections and statements per request | tiny hook in `saas/db.py::_connect_as` and `tenant_context` incrementing `contextvars` counters; emit in the same access-log line (`db_conn`, `db_queries`, `db_ms`) | Catches N+1 and chatty pages (the biggest finding here); **budget alarms** per route |
| Slow statements | log (redacted) when a statement > 100 ms: route, statement fingerprint, duration, tenant id | Finds the next `inbox_counts` before users do |
| Connect time | time `psycopg.connect` separately (`db_connect_ms`) | The only way to learn the real per-connection cost in production |
| Response size | `Content-Length` in the access log | Catches unbounded lists |
| Worker saturation | in-flight requests per worker (counter), gunicorn `--statsd`/log of queue time, `worker timeout` / restart count from Railway | Detects head-of-line blocking (P1-7/P1-8) |
| Webhook turn time | split timing: interpretation, model call, DB, send (existing "aggregate timing logs" in `saas/bot.py` can be reused) | Shows model-induced blocking |
| Pumps / worker health | existing `/health/worker` heartbeat; add pump last-run age and queue depth | Worker health |
| Database health | Supabase/Railway metrics: CPU, connections vs max, cache hit ratio, `pg_stat_statements` top 20 by total time (enable the extension), table/index size growth for `messages` | Capacity and index evidence (P3-4) |
| Field Web Vitals | first-party `static/vitals.js` (< 1 KB) using `PerformanceObserver` for LCP, CLS, INP, FCP and `navigator.sendBeacon('/_vitals')`; store `{route_template, metric, value, device_class, connection_class, build_id}` only | Real INP/LCP at p75 by page and device; replaces lab guesses. CSP already allows `connect-src 'self'` |
| Errors | unhandled-exception count per route (already logged by `_log_unexpected_error`); 503 from `db_errors` | Reliability |

Privacy: aggregate by route template and tenant id only; never store URLs with ids, query strings, message
text, names or phone numbers (the existing redaction rules apply to every new field).

## 7.2 Dashboard panels (admin console, new "Performance" page)

1. **Slowest routes (24 h / 7 d):** p95 `duration_ms`, requests, DB connections/request, queries/request,
   KB/response. Sort by p95 x volume.
2. **Budget status:** green/amber/red against the targets in doc 5 (e.g. a page > 15 queries, > 3 connections,
   > 100 KB for a list page).
3. **Per-tenant outliers:** top tenants by p95 and by rows (conversations/messages/quotations/products) - shows
   who is growing into a cliff.
4. **Database:** connections used/max, top statements by total time, slow-statement feed, `messages` size.
5. **Web tier:** in-flight per worker, restarts, memory, `worker timeout` events, webhook turn time split.
6. **Field vitals:** LCP/INP/CLS p75 per page and per device class; first-visit vs repeat.
7. **Background health:** worker heartbeat age, pump last run, queue depth.

## 7.3 Regression detection

* **CI performance budgets (no production access needed):** keep a *query-count test* per major route
  (patch `psycopg.connect` and `Cursor.execute`, as `scripts/perf_audit/measure_routes.py` does) and fail the
  build if connections or statements exceed the budget by more than a small tolerance; a *payload test* that
  renders 3,000 products / 5,000 quotations and fails over 100 KB. These are deterministic and would have caught
  every P0 finding.
* **Nightly synthetic run (staging):** run `scripts/perf_audit/*` against the staging stack and store the JSON;
  alert when a route's median regresses > 25 % vs the 7-day median.
* **Deploy markers:** include `build_id` (already computed in `pwa.build_id()`) in the logs and vitals so a
  regression is attributed to a deploy.
* **Alerts (via the existing operational alerts feed):** p95 page > 1.5 s for 10 min; DB connections > 80 % of
  max; 5xx > 1 % for 5 min; worker heartbeat stale (exists); slow-statement count spike; INP p75 > 300 ms.

## 7.4 Rollout order

(1) Per-request DB counters + connect time in the access log (small, safe, answers the biggest unknown);
(2) CI budget tests; (3) slow-statement log + `pg_stat_statements`; (4) vitals beacon; (5) dashboard page.
