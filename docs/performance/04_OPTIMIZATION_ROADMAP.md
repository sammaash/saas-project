# 4. Performance optimization roadmap

Priority = expected impact on real users x certainty of the evidence. Every item preserves Flask,
PostgreSQL/Supabase Auth/RLS and Railway, and none weakens tenant isolation. "Evidence" cites
doc 3 / doc 2. **Nothing here has been implemented; implementation waits for independent review.**

Honest framing: today's likely tenants are small, where the application is already fast. P0 items are "P0"
because they are linear-in-data cliffs sitting on the most-used page (Chats) and on every page through the badge,
and because their fixes are small and low-risk. If reviewers prefer to rank by *current* user pain, P1-1
(connection reuse) is the only item that helps every user today.

## P0 - fix before a tenant reaches thousands of conversations

| ID | Change | Evidence | Expected gain | Risk |
|---|---|---|---|---|
| P0-1 | **Make the unread badge and inbox queries not scale with total conversations**: (a) page query sorts on stored columns then runs the preview lateral for 20 rows; (b) count query without the lateral; (c) badge from a cheaper definition now, from additive `last_inbound_at/last_outbound_at` columns later | Badge 586-656 ms, count 142 ms, page 131 ms @ 20k conv.; prototypes 21 ms (page) and 123 ms (badge) | Inbox 0.95 s -> ~0.1-0.2 s @ 20k conv.; removes the +600 ms cold-cache penalty on every page | Medium: sort-order and unread semantics must stay identical (property tests against the current SQL); (c) needs an additive migration + backfill |
| P0-2 | **Paginate and filter every unbounded list**: tenant catalogue, tenant quotations, admin catalogue, admin quotations (default 25-50 rows, server-side `page`, search, status filter, count) | 969 KB / 48k nodes, 3.4 MB / 60k nodes, 14.4 MB; 21 s mobile first load | Page weight 1-14 MB -> 15-40 KB; load time seconds -> <1 s; removes a memory/timeout hazard | Low: UI change plus `LIMIT/OFFSET` (or keyset); exports (XLSX/PDF) must stay full-set |

## P1 - high-impact, benefits all users

| ID | Change | Evidence | Expected gain | Risk |
|---|---|---|---|---|
| P1-1 | **Reuse database connections**: a small per-worker `psycopg_pool` behind `saas/db.py::_connect_as`, keeping the role verification once per physical connection and always rolling back/`reset` on return; keep `set_config(..., true)` per transaction | 2-14 connections per page; no pool | Removes (connections x handshake) from every page; ESTIMATE 4-10 ms/page on a private network, 60-200+ ms on the lightest page over the internet | Medium: pool sizing vs Postgres/pooler limits; transaction-mode pooler needs `prepare_threshold=None`; must prove the tenant GUC cannot leak (existing isolation tests + a new one) |
| P1-2 | **Enable gzip/brotli** for HTML/CSS/JS/JSON (at Railway's edge if available, else a minimal WSGI middleware) | HTML 4.2-6.4x; `app.css` 58 -> 13 KB; 3.4 MB page -> 227 KB | Cuts first-visit mobile FCP by the CSS+HTML transfer time (~0.2-0.4 s on 1.6 Mbit/s); first thing to verify is whether the edge already does it | Low |
| P1-3 | **Cheaper, single-connection poll**: authorize + signature in one connection; poll interval backs off (3 s -> 10 s when unchanged, 30 s when the tab is unfocused); server returns 304-style "no change" | 2 conn + 9 q per poll, per open tab, every 3 s | 3-10x fewer polls and DB connections from the busiest background traffic | Low |
| P1-4 | **One cached tenant "shell profile"** (name, timezone, bookings nav state) per tenant with a short TTL (30-60 s) instead of three separate lookups; invalidate on the settings save | `_tenant_zone` uncached; 3 separate caches, per process | -1 connection on most pages | Low; key strictly by tenant id; never cache anything else cross-request |
| P1-5 | **Inbox live refresh without re-rendering the page**: a fragment endpoint returning only the thread list / open conversation; skip the heavy panels (records, bookings, events) on refresh | `refresh()` refetches 31-51 KB / 0.9-1.0 s page | Refresh cost ~ the poll cost; removes the periodic ~1 s stall at scale | Medium: partial-render code paths must apply the same authz and tenant checks |
| P1-6 | **Collapse the open-conversation read path** from 14 connections / 72 queries: run the read-only panels in one tenant transaction (or `asyncio`-free threadpool with pool) | 14 conn / 72 q | -10 connections on the most-used interaction; pairs with P1-1 | Medium: keep each panel's failure isolation (`_safe`) |
| P1-7 | **Gunicorn: add threads** (`--worker-class gthread --threads 4`) so a worker waiting on the database or OpenAI is not an idle process; revisit `--workers` against CPU; size DB pool for workers x threads | 2 sync workers; inline 30 s model calls | Removes head-of-line blocking of dashboard by webhook/model calls; ~4x concurrency for I/O waits | Medium: background-pump threads and the process-local rate limiter/caches need a thread-safety review; load test first |
| P1-8 | **Move AI turns off the web worker** (queue + the existing `platform_admin/worker` skeleton) | Webhook runs the turn inline; README says there is no queue | Dashboard latency no longer depends on model latency; webhook acks Meta in <1 s | High: architectural, correctness-critical (message ordering, idempotency). Do **after** P1-7 and only if monitoring shows blocking |

## P2 - medium

| ID | Change | Notes |
|---|---|---|
| P2-1 | Fold per-connection overhead into fewer statements: one `select set_config(...), set_config(...)` for tenant + limits (+ role check cached per physical connection) | 3-4 statements/connection now; 2 round trips saved per connection if no pool |
| P2-2 | Cache membership for a few seconds **only** if P1-1 is not enough, keyed by (user, tenant), invalidated on member change; otherwise keep the per-request check | Security trade-off: revocation latency. Owner decision |
| P2-3 | Drop to ~10 s `inbox_updates` server timeout and add `ETag` to `/updates` | Pairs with P1-3 |
| P2-4 | `quotations(tenant_id, customer_wa_id, created_at desc)` | 0.51 -> 0.13 ms; tiny, do with other migrations |
| P2-5 | Prefetch the 3 most-likely next navigations (`<link rel=prefetch>` for tab links on hover/touchstart) | Pages are 15-20 KB, so prefetch is cheap; **not for HTML** with `no-store` unless made `private, max-age=10` - owner decision |
| P2-6 | Measure INP/LCP/CLS in the field (first-party `web-vitals` beacon, no third-party) | Needed to replace lab guesses; CSP already allows `connect-src 'self'` |
| P2-7 | Split `app.css` (58 KB / 13 KB gz): critical shell vs page-specific | Only after compression; marginal |
| P2-8 | PDF/XLSX generation timings and, if slow, move to background | Not measured; verify first |

## P3 - longer-term

| ID | Change | Notes |
|---|---|---|
| P3-1 | Server-sent events or long-poll for inbox updates instead of 3 s polling | Only if polling cost remains material after P1-3; needs sticky connections and thread/async capacity |
| P3-2 | Per-conversation `unread_count`/`last_*` maintained by triggers | Subsumes P0-1(c) if desired |
| P3-3 | Read replica / Supabase compute upgrade | Only on evidence of CPU saturation (doc 7) |
| P3-4 | Remove redundant indexes (`messages_tenant_idx`, `conversations_tenant_idx`, `customers_tenant_idx`) | Needs production `pg_stat_user_indexes`; lowers write cost on `messages` |
| P3-5 | `pg_trgm` for substring search | Only if search is slow once P0-1 lands |
| P3-6 | Partition/archival of `messages` (375 MB / 600k rows incl. indexes in the test) | Only at much larger volumes |

## Explicitly **not** recommended

* A JavaScript SPA/framework rewrite, SSR framework, or CDN-hosted JS libraries: the front-end is already ~95 KB
  raw / ~23 KB gzip with no framework, and the measured problems are server-side.
* Disabling or bypassing RLS, caching tenant data in a shared cache without the tenant id in the key, or
  using the Supabase `service_role` key to "go faster".
* Caching authenticated HTML in the browser or service worker (current `no-store` policy is correct).
