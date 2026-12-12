# 10. T1026-F3 (T1028): one connection per open chat

**All figures below are LOCAL and SYNTHETIC**: a throwaway PostgreSQL 16 on the same machine,
the Flask test client, fake data only (the T1025 large seed and 24 fictional dev chats from
`scripts/perf_audit/seed_dev_chat.py`). Zero network latency to the database, so connection and
statement counts are the portable result; wall times are not a production claim. On Railway to
Supabase every connection also pays a TCP + TLS + auth round trip and the role-safety check.
No migration, no schema change, nothing deployed.

## What changed

* `saas/tenant_context.py`: `shared_tenant_scope(tenant_id, url)`. Inside the block, every
  `tenant_transaction` call for the SAME tenant and URL runs on ONE connection and ONE transaction
  instead of opening its own. The connection is opened lazily by the first read through `connect()`
  (the same role verification), sets `app.current_tenant_id()` with a transaction-local
  `set_config(..., true)` and the same statement/lock limits. Each call gets its own `SAVEPOINT`;
  an exception rolls back to that savepoint only and is re-raised, so the existing `_safe()`
  degradation (and the services' own try/except) keep working and the transaction is never left
  aborted. The transaction is READ ONLY: a write attempted inside fails instead of joining the
  read transaction. A different tenant or URL inside the scope still opens its own connection.
* `platform_admin/routes/tenant_dashboard.py`: `_render_inbox` runs the page's reads
  (inbox list, counts, conversation, messages, customer, signature, window, records, events,
  consent, identifiers, bookings card/state, shell profile) inside the scope, then renders after
  it has closed. The membership check stays in the route decorator, before any tenant data is
  read, on its own connection. The shell badge reuses the request's own `inbox_counts` figure
  (request-scoped, `g`), and the 30 s bookings-nav cache is filled on the shared connection.
  No cache gained entries or a longer life; the shell-profile cache rules are untouched.
* Not touched: writes (reply, take over / resume AI, needs-attention, template send), the
  24-hour window rule, consent, handover, webhooks, `DB_POOL_MAX_IDLE=0`, `GUNICORN_THREADS=1`.

## Before / after (local, synthetic; `scripts/perf_audit/measure_routes.py`)

Raw output: `data/T1028_before_warm.json`, `data/T1028_before_cold.json`,
`data/T1028_after_warm.json`, `data/T1028_after_cold.json`. "Cold" empties the per-process
display caches before each request (a user whose last click was over 30 s ago); "warm" is the median
of 5 requests after one warm-up request.

| Route | Tenant | Caches | Connections before -> after | Statements before -> after |
|---|---|---|---|---|
| Open chat | dev (24 chats) | warm | 13 -> **2** | 66 -> **33** |
| Open chat | dev (24 chats) | cold | 15 -> **2** | 77 -> **38** |
| Open chat | T1025 large (20,000 chats) | warm | 13 -> **2** | 66 -> **33** |
| Open chat | T1025 large (20,000 chats) | cold | 15 -> **2** | 77 -> **38** |
| Inbox | dev | warm | 4 -> **2** | 20 -> 14 |
| Inbox | dev | cold | 6 -> **2** | 31 -> 19 |
| Inbox | T1025 large | warm | 4 -> **2** | 20 -> 14 |
| Inbox | T1025 large | cold | 6 -> **2** | 31 -> 19 |

Budget: open chat <= 3 connections and <= 40 statements; plain inbox <= 2 connections. The two
connections are the membership check and the shared tenant transaction. Wall time on this
zero-latency local setup moved little (about 60 -> 22 ms dev chat); the saving that matters in
production is the 11 to 13 avoided connection set-ups, which cannot be measured locally.

## Tests (`tests/test_chat_one_connection.py`, real PostgreSQL, real RLS)

* budget: connections and statements for the open chat (cold and warm), the plain inbox, the large
  tenant when seeded (skipped otherwise), and a guard that the old path really exceeds the budget;
* per-panel failure: each optional panel is made to fail with a real SQL error inside the shared
  transaction, one at a time and together; the chat opens, that panel shows its default, every
  other panel and the later reads are intact; a failing required read still fails the request;
* tenant isolation: another tenant's conversation id is 404 with no leaked text, no tenant-two rows
  in any panel, a non-member is refused before any tenant data read, and a read for another tenant
  inside the scope uses its own connection and RLS context;
* result equality: the page's context and HTML are identical to the old one-connection-per-panel
  path (same fixtures), for the open chat and the inbox, and also with `INBOX_MESSAGE_MARKS=0`,
  the exact code path of a database without migration 0065 (the test database has 0065 applied).

## Notes

* Savepoints are not released on success (a RELEASE per panel would cost about 12 statements);
  they end with the transaction.
* The scope is not a cache and keeps nothing across requests.
* Cold-cache chat statements (38) leave little headroom under 40; a tenant with bookings on adds
  a few statements for the bookings card (still one connection).

## Review round 1 (T1028 r1): extra test coverage

* Per-panel failure tests now also cover the channel summary, the unread badge (counts failing,
  fallback read failing, request override, nothing cached after a failure), the shell profile
  (name falls back, failed read not cached), the bookings state, the bookings card and the next
  booking (bookings are switched "on" only inside the test, by a read that still runs in the shared
  transaction). Each asserts the chat opens, only that panel degrades and every later read is intact.
* `ChatOneConnectionWithoutMigration0065Tests` runs the whole open-chat suite (budget, degradation,
  isolation, result equality) with migration 0065 REALLY absent: it applies 0065's documented
  rollback to the disposable test database for the class and re-applies the migration file in
  `tearDownClass`. (A second scratch database is impossible: the migration pre-checks refuse roles
  shared between databases of one cluster.) Local/synthetic, like everything above.
