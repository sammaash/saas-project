# Samma performance audit (T1025)

Audit-only deliverable. **No production code, migration, dependency, CI or setting was changed.** The only
additions are these documents, the raw data in `data/`, and the reproducible measurement tooling in
`scripts/perf_audit/`.

| # | Document |
|---|---|
| 1 | [Executive performance report](01_EXECUTIVE_REPORT.md) |
| 2 | [Page-by-page performance audit](02_PAGE_BY_PAGE_AUDIT.md) |
| 3 | [Backend and database audit](03_BACKEND_AND_DATABASE_AUDIT.md) |
| 4 | [Optimization roadmap (P0-P3)](04_OPTIMIZATION_ROADMAP.md) |
| 5 | [Performance targets](05_PERFORMANCE_TARGETS.md) |
| 6 | [Implementation plan](06_IMPLEMENTATION_PLAN.md) |
| 7 | [Monitoring recommendations](07_MONITORING_RECOMMENDATIONS.md) |

## How the numbers were produced (and what they are not)

Everything labelled **MEASURED** was taken on a throwaway local stack built from this repository at
`f4fd51d`: PostgreSQL 16 with all 64 migrations applied, the real `app_backend` role (so RLS was active),
the real Flask app, 2 gunicorn workers (as in the `Procfile`) and headless Chromium (Playwright).

* **Datasets.** *Small* = the repository's dev seed (Cindy Bakes). *Large* = a synthetic, fake-data tenant
  (`scripts/perf_audit/seed_large_tenant.sql`): 20,000 customers, 20,000 conversations, 600,000 messages,
  5,000 quotations, 3,000 products. A tenant with this much data is **larger than anything we know to be
  live today**; "large" shows where the design stops scaling, not what users feel this week.
* **Network.** The database is on loopback, so database round trips cost ~0 ms. **Every absolute time here
  therefore understates production**, where each database connection also pays TCP + TLS + Supavisor/Postgres
  authentication to Supabase. Connection and query *counts* are the portable result; any production-latency
  figure derived from them is marked **ESTIMATE**.
* **Browser.** Lab metrics (FCP, LCP, CLS, TTFB, load) in headless Chromium, desktop profile with no throttling
  and mobile profile (390 px, 150 ms RTT, 1.6 Mbit/s down, 4x CPU slowdown). "First" = empty HTTP cache;
  "repeat" = second load in the same browser context.
* **Not measured** (tool or environment limits; no figures invented): INP (needs real interactions - lab
  runs do not produce it; recommended via field RUM, see doc 7); real JS memory (`performance.memory` is
  coarse in headless Chromium and returned ~9.5 MB for every page, so it is not reported as a finding);
  Railway CPU/RAM/restarts and Supabase connection counts, pooler mode and `pg_stat_statements` (no access to
  either platform from this session); production TTFB; Meta/OpenAI latencies.
* Repeat-run medians: 5 runs warm, 3 runs cold. A "cold caches" run clears the per-process TTL caches
  (`_UNREAD_CACHE` 5 s, `_NAME_CACHE` 300 s, `_BOOKINGS_NAV_CACHE` 30 s) before each request, which models a
  user whose previous click was more than 5 s ago.

Re-run: see `scripts/perf_audit/` (`seed_large_tenant.sql`, `measure_routes.py`, `measure_admin.py`,
`serve.py`, `measure_browser.js`). Every script refuses a non-loopback database with an explicit check (not `assert`). Load the large seed only via `seed_large_tenant.py --i-understand-this-is-a-throwaway-local-db` (raw `psql -f` aborts on a SQL-level guard).
