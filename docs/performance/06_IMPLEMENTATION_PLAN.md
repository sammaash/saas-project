# 6. Implementation plan

For each change: what, where, benefit, risk, and how to prove it. **Do not start until the audit is
independently reviewed and approved.** Suggested order: P0-2 -> P0-1 -> P1-2 -> P1-1 -> P1-4/P1-6 -> P1-3/P1-5 -> P1-7.
Each step ships alone (small PR, one revert), behind no schema change except P0-1(c).

Common test gate for every step: `pytest -q` against the CI Postgres service (RLS isolation suite included),
`scripts/perf_audit/measure_routes.py` and `measure_browser.js` before/after on the same synthetic dataset, and
a manual cross-tenant check (tenant A's id must still return 403/404 for tenant B's user).

## P0-2 Paginate unbounded lists
* **Files:** `platform_admin/services/catalogue.py::list_catalogue`, `services/quotations.py::list_quotations`,
  `routes/tenant_dashboard.py` (`catalogue`, `quotations`), `templates/tenant_catalogue.html`,
  `templates/tenant/quotations.html`, `static/catalogue.js` (client-side filtering must become server filtering
  or keep working on the current page), admin equivalents in `routes/__init__.py` and their templates.
* **Approach:** `page`/`page_size` (default 25, max 100) + `count(*)`; search via `ILIKE` on the indexed
  `name_normalized` / quotation number; reuse the inbox/enquiries pager component. Keep XLSX/PDF exports on the
  full, tenant-scoped set (stream, do not render HTML).
* **Benefit:** 1-14 MB -> ~20-40 KB; seconds -> <1 s at scale. **Risk:** low (behavioural: bulk-select actions
  that assume the whole list on one page). **Tests:** new route tests with >page-size rows for both tenants;
  assert other tenant's rows never appear; budget test that the HTML for 3,000 products stays under 100 KB.

## P0-1 Inbox and badge queries
* **Files:** `platform_admin/services/customers.py::inbox_threads`, `inbox_counts`, `_UNREAD_COUNT_SQL`;
  `routes/tenant_dashboard.py::_render_inbox`, `_unread_total`. (c) only: new additive migration
  `0065_conversation_unread_markers.sql` (`conversations.last_inbound_at`, `last_outbound_at` nullable +
  backfill in batches, partial index on `(tenant_id, last_inbound_at) where ...`, maintained by the message
  insert path or a trigger). Reversible: columns/indexes can be dropped; no destructive SQL; applies via the
  normal migration runner and the ledger-parity test (`tests/` migration numbering guard).
* **Steps:** (1) pure query change, no schema: page query selects the 20 conversations from stored columns,
  then lateral for the preview; count query drops the lateral; (2) badge: "newest message is inbound"
  definition guarded by a **differential test** that runs old and new SQL on randomized message sets (ties, nulls,
  mixed types) and asserts identical unread sets; (3) optional migration to make it index-only.
* **Benefit (measured prototypes):** page 126 -> 21 ms; badge 656 -> 123 ms (then ~1-5 ms with (3)).
  **Risk:** ordering regressions (shipped key includes the latest message time) - cover with the existing
  `tests/test_chat_workspace.py` ordering/unread tests plus the differential test. **Rollback:** revert the PR;
  (3) is independent and optional.

## P1-2 Compression
* **First:** check whether Railway's edge already gzips (`curl -sI -H 'Accept-Encoding: gzip' <prod>/static/app.css`).
  If not, add a ~25-line WSGI middleware (stdlib `gzip`, text types only, >= 500 bytes, `Vary: Accept-Encoding`,
  skip `Content-Encoding` already set and streamed PDFs/XLSX), in `platform_admin/app.py`. No new dependency.
* **Risk:** BREACH-class concerns for pages that reflect secrets next to attacker-controlled input: pages carry a
  per-session CSRF token; mitigate by not compressing responses to POST and masking the token per response, or by
  restricting compression to static assets + GET pages without secrets. Decide with security review.
* **Test:** unit test for headers/round-trip; MEASURED before/after FCP on `mobile-4g`.

## P1-1 Connection reuse
* **Files:** `saas/db.py::_connect_as`/`connection`, `saas/tenant_context.py::tenant_transaction`,
  `saas/tenant_membership.py::member_transaction`, `platform_admin/worker/*` (own connections, leave as is
  initially). Add `psycopg_pool` (same distribution family as the existing driver; this **is** a new
  dependency - acceptable only if the reviewer agrees; the alternative is a ~60-line thread-safe pool in
  `saas/db.py`).
* **Invariants to preserve and test:** (1) role verification runs once per new physical connection and again on
  any reconnect; (2) every checkout begins a transaction and ends with commit/rollback so `set_config(..., true)`
  cannot survive; (3) `reset`/`discard` on any error; (4) max pool size x workers x threads <= connection budget;
  (5) a unit test that tenant A's setting is absent on the next checkout; (6) statement/lock timeouts still
  applied per transaction.
* **Pooler mode:** confirm Supavisor/PgBouncer mode first. Transaction mode: set `prepare_threshold=None`;
  session mode or direct: default.
* **Benefit:** ESTIMATE only (doc 1); verify with connect-time metric before/after. **Rollback:** feature flag
  `SAAS_DB_POOL_SIZE=0` = current behaviour.

## P1-4 / P1-6 Fewer connections per page
* **Files:** `routes/tenant_dashboard.py` (`_tenant_zone`, `_workspace_name`, `_render_inbox` panels),
  `services/customers.py` (`recent_records`, `conversation_events`), `services/message_templates.py`
  (`window_state`, `consent_state`), `services/identity.py`.
* **Approach:** one cached "tenant shell profile" (name, timezone, bookings state), TTL <= 60 s, key = tenant id,
  value = non-sensitive display fields only; open-conversation read panels share one `tenant_transaction`
  (keep `_safe` isolation by catching per panel inside the transaction using savepoints).
* **Test:** query-count budget tests (patch `psycopg.connect`, assert <= N for each route) using the
  `measure_routes.py` instrumentation; a cross-tenant cache test.

## P1-3 / P1-5 Cheaper inbox refresh
* **Files:** `static/inbox.js` (interval/backoff, fragment swap), `routes/tenant_dashboard.py::inbox_updates`
  (+ new `inbox/fragment` GET), `templates/tenant/inbox.html` (split list and chat into includes).
* **Approach:** one connection for authorization + signature; `ETag`/304; exponential backoff to 10 s on no
  change, reset on change/focus; fragment endpoint reuses the same `member_required` guard and queries.
* **Risk:** typed-but-unsent composer text must survive refresh (existing behaviour; keep its tests).

## P1-7 Threads (and P1-8 queue)
* **Files:** `Procfile` only for P1-7 (`--worker-class gthread --threads 4`), after a thread-safety review of
  module-level dicts (`_UNREAD_CACHE`, `_NAME_CACHE`, `_BOOKINGS_NAV_CACHE`, rate limiter, pumps).
* **Test:** staging load test (k6/locust, not run here) with N open inboxes + webhook replays against a stub
  model with 5-10 s latency; success = dashboard p95 unaffected.
* **P1-8:** separate design review; not scheduled until monitoring (doc 7) shows model calls blocking pages.

## Migration and security checklist for the whole programme
No RLS change; no `service_role`; no cache without tenant id; HTML stays `no-store`; migrations additive and
numbered after 0064; each PR re-runs the isolation suite and `db/s6_security_inventory` checks.
