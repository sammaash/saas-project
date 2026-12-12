# 1. Executive performance report

## Verdict

**Samma is lean on the wire and fast for small tenants, but it is built in a way that will not stay fast as
tenants grow, and it spends most of its server time on avoidable database connections.** The frontend is not
the problem. The backend access pattern and a handful of unbounded queries are.

* **Small tenant (dev seed), MEASURED:** server time 9-35 ms per page, 15-23 KB of HTML, first paint 45-220 ms
  on desktop, ~730-900 ms on emulated mobile 4G (first visit), ~95-145 ms on repeat visits. That is good.
* **Large tenant (20k conversations, 3k products, 5k quotations), MEASURED:** the inbox takes **~900-950 ms of
  database time per page load**; **every other page costs +~600 ms whenever the unread-badge cache is cold**
  (5 s TTL, per worker process); the tenant **catalogue page is 969 KB / 48,280 DOM nodes** and the
  **quotations page 3.4 MB / 60,299 DOM nodes** (21 s to load on emulated mobile 4G, first visit); the platform
  admin catalogue is **14.4 MB** of HTML.
* **Request overhead (all tenants), MEASURED as counts:** a trivial page (Settings) opens **2 database
  connections and 9-10 queries**; opening a conversation in the inbox opens **14 connections and 72 queries**.
  Nothing is pooled: every service call opens, authenticates, role-verifies and closes its own connection.
  In production each of those connections also pays TCP + TLS (if any) + authentication + the role-verification
  query in `saas/db.py::_connect_as`, which the loopback test cannot show. **ESTIMATE:** ~2-5 ms per connection if
  the application database is on Railway's private network (as `docs/STAGING_ENVIRONMENT.md` describes for
  staging), 30-100 ms per connection if it is reached over the internet through a Supabase pooler. The repository
  does not say which applies to production, so the production cost cannot be stated; confirm with the
  timings in doc 7. Either way the *count* is the lever.

## Most serious bottlenecks (ranked by expected user impact)

1. **Unread-badge and inbox queries are O(conversations).** `inbox_counts` (badge on every tab) executes two
   correlated sub-selects per conversation: 586 ms at 20k conversations (EXPLAIN: 618,389 buffer hits, 18,000
   loops x 2). `inbox_threads` runs a lateral "latest message" for every conversation twice (once to count,
   once to sort) before taking 20 rows: 142 ms + 131 ms. Cost grows linearly with tenant size; the cache only
   hides it for 5 s per process.
2. **No connection reuse** (`saas/db.py::_connect_as`, `saas/tenant_context.py::tenant_transaction`). Each
   request spends one connection on the membership check and then one per service call (`_tenant_zone`,
   `customers_service.*`, `templates_service.*`, ...). This is the largest *constant* cost on every page.
3. **Unbounded list pages.** Tenant catalogue and quotations, and admin catalogue and quotations, render every
   row with no pagination. At 3,000 products / 5,000 quotations the browser is handed 1-14 MB of HTML.
4. **No HTTP compression** anywhere (no gzip/br middleware; `Content-Length` equals decoded size on the local
   stack). Measured gzip ratios: HTML 4.2-6.4x, `app.css` 58.5 KB -> 12.9 KB. Verify whether Railway's edge
   already compresses; if it does, this drops in priority.
5. **Inbox auto-refresh re-renders the whole inbox.** Each open inbox tab polls every 3 s (2 connections + 9
   queries per poll); on any change it re-fetches the full inbox HTML (31-51 KB, ~0.9-1.0 s of server time at
   scale) and swaps it into the DOM.
6. **Capacity of the web tier.** `Procfile` runs 2 *sync* gunicorn workers, no threads, and
   `docs/STAGING_ENVIRONMENT.md` describes a single replica. A worker is blocked for the whole duration of every
   database wait, every 3-second inbox poll, and - because the WhatsApp webhook runs the whole AI turn inline
   (`routes/__init__.py::whatsapp_webhook`, OpenAI timeout 30 s) - for as long as a model call takes. Two
   customer messages being answered at the same time can occupy both workers and stall every dashboard page.
   **Estimate (not measured):** with ~10-20 ms per poll on a nearby database, 2 workers could serve a few
   hundred open inbox tabs from polling alone; at ~100 ms per poll (remote database) about 60. Both numbers
   ignore navigation traffic and webhook turns.

## What is already good (kept; do not "optimize" these away)

* Static assets: fingerprinted (`?v=<sha256>`), `Cache-Control: public, max-age=31536000, immutable`, service-worker
  cache-first for fingerprinted files. Repeat visits fetch 0 bytes of CSS/JS (MEASURED).
* No third-party scripts, no web fonts (system font stack), no images in page chrome; 1 CSS + 1-2 deferred JS
  files; CLS = 0.000 on every page except one transient 0.042 on a 48k-node page.
* The whole front-end payload (CSS+JS for the inbox) is ~95 KB raw / ~23 KB gzip. Bundle size is *not* a
  problem; do not introduce a SPA framework to fix it.
* Tenant dashboard pages already paginate the inbox (20/page), enquiries and message history (50).
* RLS is cheap here: plans show the tenant predicate as an index/filter condition; RLS was not a measured
  bottleneck. The expensive queries are expensive because of their shape, not because of RLS.
* Request ids and per-request `duration_ms` are already logged (`platform_admin/observability.py`) - the
  monitoring foundation exists.

## General system health

Functionally healthy and carefully built (statement/lock timeouts, fail-closed auth, tenant isolation,
structured redacted logs, 141 test files). Performance risk is concentrated in a small number of access
patterns that are cheap to fix without changing architecture. No evidence supports moving away from Flask,
PostgreSQL/Supabase Auth/RLS or Railway.

## Honest caveats

All timings were taken without production network latency and without access to Railway/Supabase metrics, so
the absolute magnitudes of per-connection cost in production are estimates. The "large" tenant is synthetic
and bigger than known live tenants; today's real users are most likely on the "small" profile and will not
see the 600-950 ms cliffs yet. The cliffs matter because they are linear in data and in concurrent users, and
because they land on the single most-used page (Chats) and, via the badge, on every page.
