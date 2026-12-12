# 3. Backend and database audit

Evidence legend: **MEASURED** (local stack, README), **CODE** (read from source, not timed), **ESTIMATE**.
The database is PostgreSQL 16 with the real roles and RLS; `app_backend` owns no tables and has no BYPASSRLS,
so the measured plans include RLS.

## 3.1 Request lifecycle and connection pattern (CODE + MEASURED)

* `saas/db.py::_connect_as` opens a **new** connection for every call (`psycopg.connect`), then runs a
  role-verification query joining `pg_roles`/`pg_class`/`pg_roles` and rolls back, before the caller's own
  statements. `saas/tenant_context.py::tenant_transaction` then runs `set_config('app.tenant_id', ..., true)`
  and a statement-timeout statement, runs the query, commits and **closes the connection**. There is no pool and
  no request-scoped connection.
* `authz._tenant_guard` re-checks membership on **every** request through a separate connection
  (`tenant_membership.membership_for`). The security property (revocation takes effect immediately) is good;
  the cost is one connection per request.
* A typical read page therefore has this shape: membership connection -> one connection per service call
  (`_tenant_zone` -> `get_profile`, page data, `templates_service.window_state`, `customers_service.recent_records`
  (2 connections: orders and quotations), `conversation_events`, consent, identifiers, bookings card, ...).
* **Measured result:** floor of 2 connections / 9-10 queries; Enquiries 3 / 16; Handovers 4 / 20; Bot quality
  4 / 25; Automations 6 / 44; Inbox 5 / 26 (7 / 37 cold); **open conversation 14 / 72**. About half of all
  statements are per-connection overhead (role check, limits, tenant context), not data access.
* `_tenant_zone` (a profile read for the display timezone) has no cache, while the business name beside it is
  cached for 300 s per process. `_bookings_nav` is cached 30 s, the unread badge 5 s, all per gunicorn worker
  (2 workers => caches are not shared; a user bouncing between workers sees cold caches).

## 3.2 Inbox queries (MEASURED, EXPLAIN ANALYZE, 20,000 conversations / 600,000 messages)

| Statement (`platform_admin/services/customers.py`) | As shipped | Notes |
|---|---:|---|
| `inbox_counts` (unread badge, every workspace page on cache miss) | **586-656 ms** | Seq Scan conversations + customers, then 18,000 x (index scan for last outbound + index scan for inbound-after) = 618,389 buffer hits |
| `inbox_threads` count query | 142 ms | lateral "latest message" for every conversation just to count rows |
| `inbox_threads` page query | 131-150 ms | same lateral for every row, plus the unread sub-select, then top-N sort |
| `inbox_signature` (poll) | 12-14 ms | 2 connections, 9 queries per poll |
| Whole `/inbox` page | **900-960 ms** | of which ~890 ms database |

Prototype rewrites, run read-only on the same data (`EXPLAIN ANALYZE`, nothing applied anywhere):

* **Page query, "sort on stored columns first, lateral only for the 20 survivors": 21 ms vs 126 ms** (6x).
  Caveat: the shipped sort key also uses the latest message's `received_at`
  (`greatest(last_message_at, preview.received_at, created_at)`); sorting by `greatest(last_message_at,
  created_at)` first requires `last_message_at` to be reliably maintained on every inbound/outbound message. Application code
  touches it (`update_conversation_activity`, `_touch_conversation`) in a *separate* transaction from the message
  insert, so this must be proven by a test (or enforced by a trigger) before it becomes the sort key.
* **Badge, "unread = newest message is inbound" (one backward index probe per conversation): 123 ms vs 656 ms**
  (5x). Equivalent to the shipped definition (inbound messages after the last outbound) except on exact
  `received_at` ties and for conversations whose newest message is another type; a property test against the
  old SQL is required before adoption. Still O(conversations).
* The scale-proof fix is an **additive** denormalization: `conversations.last_inbound_at` / `last_outbound_at`
  (or an `unread_count`), maintained by the message-insert path, with a partial index. Then the badge is an
  index count over rows with `last_inbound_at > coalesce(last_outbound_at, '-infinity')` and the per-row
  unread figure is a column read. This needs a migration and a backfill; it is the only recommendation in this
  audit that does (doc 6).

Search (`?q=`) is not slower than the unfiltered page (930 ms vs 940 ms): `lower(...) like '%x%'` cannot use an
index, but it is applied after the same O(N) work. Revisit `pg_trgm` only after the O(N) work is gone.

## 3.3 Unbounded lists (CODE + MEASURED)

* `quotations_service.list_quotations` and `catalogue_service.list_catalogue` (tenant) and their admin
  counterparts return every row, and the templates render every row (no `LIMIT`, no `page`). Measured:
  tenant catalogue 969 KB / 48,280 DOM nodes (3,000 products); tenant quotations 3.4 MB / 60,299 nodes (5,000);
  admin catalogue 14.4 MB; admin quotations 1.6 MB. The database part is small (8-17 ms); the cost is
  serialization, template rendering and the browser.
* Already bounded (keep): inbox (20/page), enquiries/customers (paginated), messages (50 + "load earlier"),
  alerts and audit (`limit` parameters).

## 3.4 Indexes (MEASURED where stated)

* No missing index was found on the measured hot paths other than inbox ordering, which is better fixed by the
  query shape (3.2). `conversations` has no `(tenant_id, last_message_at desc)` index; once the page query sorts
  on stored columns first, add `(tenant_id, status, needs_attention desc, last_message_at desc)` or similar
  and re-run EXPLAIN - do not add it before the query change, an index alone does not fix the current plan.
* `quotations(tenant_id, customer_wa_id, created_at desc)` would help `recent_records` and the display-name
  fallback: **0.51 ms -> 0.13 ms** per lookup at 5,000 quotations. That is a real but tiny gain; low priority.
* **Redundant indexes (CODE, apply only with production `pg_stat_user_indexes` evidence):** `messages_tenant_idx`,
  `conversations_tenant_idx`, `customers_tenant_idx` are prefixes of other indexes. `messages` carries 13
  indexes (several partial); every inbound/outbound message pays that write amplification (not measured).
* RLS: the policy predicate shows as an index/filter condition on `tenant_id`; it was not a bottleneck. The
  statement `app.current_tenant_id()` is `STABLE`, which lets the planner use it in index conditions. Do not
  change RLS to speed anything up.

## 3.5 Connections, pooling and limits (CODE; production values unknown)

* Connect timeout 5 s, statement timeout 15 s, lock timeout 5 s (`saas/db_errors.py`) - sensible; keep.
* Each gunicorn worker can have only one request in flight (sync), so concurrent connections are bounded by
  workers x connections-per-request (small today). Moving to threads or a pool (doc 4) changes this and must
  be sized against the Postgres/pooler `max_connections`, which the repository does not reveal.
* **Pooler mode matters** for pooling: with Supavisor/PgBouncer in *transaction* mode a client-side pool is
  still safe because tenant context is set with `set_config(..., true)` (transaction-local); disable
  server-side prepared statements (`prepare_threshold=None`) in that mode. In *session* mode or a direct
  connection, a small `psycopg_pool` per worker is the simplest option.

## 3.6 Synchronous and background work (CODE)

* The WhatsApp webhook executes the complete turn inline (interpretation, model call with a 30 s timeout,
  persistence, outbound send). A model call therefore holds one of the 2 web workers.
* Broadcast and automation pumps (`broadcast_pump`, `automation_pump`) run as daemon threads **inside each
  gunicorn worker** when enabled, so with 2 workers there are 2 loops. Row claims use `for update skip
  locked`, so duplicates are prevented, but each loop polls the database every 15-120 s and they compete with
  request threads for the GIL. A `platform_admin/worker/` skeleton exists but contains no jobs.
* PDF generation (`reportlab`) and XLSX import/export (`openpyxl`) run in the request; not measured.
* Login rate limiter is process-local (2 workers => per-process counts); acceptable, noted for completeness.

## 3.7 Payload, serialization and caching (CODE + MEASURED)

* Every HTML response is `Cache-Control: no-store` (a deliberate privacy choice; keep). No `ETag`/conditional
  responses, no compression. Server-rendered HTML is 14-23 KB for ordinary pages.
* The inbox refresh replaces the DOM from a full page fetch (`inbox.js::refresh`): 31-51 KB of HTML and the full
  inbox query cost for any change signalled by the poll.
* Session cookie is signed and carries the tenant/admin identity plus admin playground state
  (`playground_histories`, `playground_carts`); size not measured. Check it stays under the 4 KB cookie limit
  for admin sessions that use the playground.

## 3.8 Infrastructure (limited evidence)

Not measurable from this session: Railway CPU/RAM/restarts, deploy and cold-start time, Supabase/Postgres
connection counts, pooler mode, `pg_stat_statements`, slow-query log, log volume. Facts from the repository:
1 web service / 1 replica / 512 MB-1 GB (`docs/STAGING_ENVIRONMENT.md`, staging), 2 sync workers,
`verify_startup_database` at import time (`railway_app.py`; opens connections before the first request, so cold
start includes database reachability), JSON logs to stdout with optional Loki shipping through a bounded queue
(non-blocking). **Growth:** the current shape is comfortable for tens of small tenants. It is not comfortable
for one tenant with ~10^4 conversations (P0 items) or for many concurrently open inboxes (P1 items).
