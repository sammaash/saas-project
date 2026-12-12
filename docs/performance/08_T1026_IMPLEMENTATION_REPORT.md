# T1026 - Performance implementation report and production runbook

Scope: stage 1 of the T1025 roadmap. Everything below is **implemented and tested in this branch**;
items not listed are **not done** (see "Not done"). All numbers are synthetic/local unless marked.

## Implemented

| Roadmap | Change | Files |
|---|---|---|
| P1-2 | gzip for HTML/CSS/JS/JSON/SVG (>=500 B, only when client accepts gzip, `Vary: Accept-Encoding`, weak ETag, never on errors/HEAD/ranges/binary). Disable with `HTTP_COMPRESSION=0` if the edge already compresses. `Cache-Control: no-store` on pages is untouched. | `platform_admin/compression.py`, `platform_admin/app.py` |
| P0-2 | Server-side pagination (25/page, `?page=`, look-ahead row for "Next", no count query) for the tenant catalogue and tenant quotations. Variants and delivery state are loaded only for the page. Exports stay full-set (they use the unpaged functions). | `saas/tenant_admin.py`, `platform_admin/services/{catalogue,quotations}.py`, `routes/tenant_dashboard.py`, templates |
| P0-1 (part) | Inbox row-count query no longer runs the latest-message lateral unless a text search needs it; unread badge and "unread" filter use `EXISTS` (stops at first waiting message) instead of counting all. Semantics are identical. | `platform_admin/services/customers.py` |
| P1-3 (part) | Inbox poll backs off 3 s -> 10 s after ~30 s without change; resets on change, tab focus, key or pointer activity. Hidden tabs still do not poll. | `platform_admin/static/inbox.js` |
| P1-7 (part) | Gunicorn `gthread`, `--threads ${GUNICORN_THREADS:-4}`, `--workers ${WEB_CONCURRENCY:-2}`, `--keep-alive 5`, timeout unchanged. | `Procfile` |

## Revision 1 additions

| Change | Detail |
|---|---|
| P1-1 connection reuse (opt-in) | `saas/db.py`: with `DB_POOL_MAX_IDLE=N` (default 0 = off, behaviour unchanged) `close()` on a connection from `connect()`/`connect_platform()` rolls back and parks the already role-verified connection for reuse. Keyed by (url, role) so `app_backend` and `saas_platform_admin` never mix; only idle (transaction status IDLE, autocommit off) connections are parked; idle list bounded per process; expired (`DB_POOL_MAX_AGE`, default 300 s) or dead (liveness `select 1`) connections are discarded and replaced. Tenant context is transaction-local so the rollback clears it. Bounds the connection ceiling to roughly `WEB_CONCURRENCY x GUNICORN_THREADS` active + `N` idle per worker. |
| Compression streaming guard | `platform_admin/compression.py` skips streamed (generator) responses; static-file passthrough is still compressed. Regression test added. |

Safe starting defaults to validate in staging: `WEB_CONCURRENCY=2`, `GUNICORN_THREADS=4`, `DB_POOL_MAX_IDLE=2`
(worst case 2 x (4 + 2) = 12 connections per dyno-process group). Roll back by setting `DB_POOL_MAX_IDLE=0`
and `GUNICORN_THREADS=1`; raise only if Postgres/pooler connection count stays under ~70% of its limit and p95 does not regress.
These thresholds are **not yet validated under load**.

## Revision 2 additions

* Added unmocked service-level tests (`QuotationServicePagingTests`) that run the real
  `list_quotations` and `delivery_overview` code with a recording cursor: LIMIT/OFFSET are bound and
  clamped, SQL stays tenant-scoped, and delivery state is read only for the returned page's ids.
* No other code changed. The remaining review findings (below) need staging, a seeded database, or
  OpenAI access, none of which this cloud session has. They are **not** claimed as done.
* The task is therefore a **Stage 1** delivery. The owner should either approve splitting the items in
  "Not done" into follow-up tickets (each with the T1025 acceptance criteria) or keep T1026 open.
* Staging load validation (worker/thread/`DB_POOL_MAX_IDLE` against real Postgres/pooler limits) and
  p95/p75 before/after figures remain outstanding; production defaults for pooling must not be set until
  that evidence exists (reuse stays off by default).

## Measurements (synthetic, local; not production)

* Static assets, raw -> gzip level 5: `app.css` 58,471 -> 13,333 B; `inbox.css` 15,085 -> 3,775 B;
  `inbox.js` 12,287 -> 3,955 B; `shell.js` 9,923 -> 3,128 B. T1025 measured HTML 4.2-6.4x.
* Pages: the T1025 baselines (tenant catalogue 969 KB / 48k DOM nodes at 3,000 products; quotations
  3.4 MB / 60k nodes at 5,000) become one 25-row page. Not re-measured with the T1025 seeding tool in
  this run; run `scripts/perf_audit` against a loopback database to produce the "after" figures.
* The inbox query EXPLAIN gain (count without lateral, EXISTS badge) was **not** timed at 20k
  conversations here; T1025 prototypes suggest the badge improves ~5x and the count query avoids the
  per-row lateral. Verify with `scripts/perf_audit` before quoting.
* No p95/p75 figure is claimed. Production measurement requires staging/production access.

## Tests

`tests/test_performance_t1026.py` (14 tests): gzip behaviour and round trip, real static CSS compressed,
pages stay `no-store`, route paging arguments and Next/Previous links, paged catalogue SQL is
tenant-scoped, DB-backed page partition equals full catalogue and never crosses tenants, Procfile,
polling backoff. Existing unread/inbox DB tests (`test_chat_workspace`, `test_tenant_inbox`) pass
against PostgreSQL 16 with the migrations applied.

## Not done (needs owner decision, credentials or a later stage)

Staging-validated connection pooling sizing (the opt-in reuse above is implemented, untested against a real pooler), per-request connection collapsing (P1-6), shell-profile cache (P1-4),
fragment refresh of the inbox (P1-5), moving AI turns off the web worker (P1-8), admin-dashboard
pagination (`routes/__init__.py`), additive `last_inbound_at` columns/indexes (P0-1c), CSS/JS splitting,
field web-vitals. Independent OpenAI review and staging deployment were **not** performed: this
session has no OpenAI or staging credentials, and deployment is out of scope for the engineer role.

## Production runbook (requires explicit approval; do not auto-deploy)

1. Deploy to staging first. Check `Content-Encoding: gzip` on `/static/app.css` and an HTML page, and that
   Railway's edge is not already compressing (if it is, set `HTTP_COMPRESSION=0`).
2. Gunicorn threads: the process-local caches/limiter and the pump daemon threads are now shared by 4
   threads per worker. Watch DB connection count (workers x threads upper bound) against
   Postgres/pooler limits; set `GUNICORN_THREADS=1` for the previous behaviour.
3. Verify catalogue/quotations paging with a tenant that has > 25 rows and that XLSX/PDF exports are unchanged.
4. Rollback: `git revert` the merge, or set `HTTP_COMPRESSION=0` and `GUNICORN_THREADS=1` without a redeploy of code.
No migration is included.
