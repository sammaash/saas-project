# T1026 - Performance implementation report and production runbook

Scope: **Stage 1** of the T1025 roadmap. This branch does not complete the whole T1025 programme;
the remaining items are split into follow-up tasks with acceptance criteria in
`09_T1026_SCOPE_SPLIT.md`. The owner confirmed the split explicitly on 2026-12-12 (to the Claude Code
operator running r5; earlier revisions stated an approval that Samma Ops had no record of). Everything in the tables below is
implemented and tested in this branch. The current status of every item is in "Status after r4";
earlier revision sections are history. All numbers are synthetic/local unless marked.

## Implemented

| Roadmap | Change | Files |
|---|---|---|
| P1-2 | *(narrowed in r4 to static assets only - see Revision 4)* gzip for HTML/CSS/JS/JSON/SVG (>=500 B, only when client accepts gzip, `Vary: Accept-Encoding`, weak ETag, never on errors/HEAD/ranges/binary). Disable with `HTTP_COMPRESSION=0` if the edge already compresses. `Cache-Control: no-store` on pages is untouched. | `platform_admin/compression.py`, `platform_admin/app.py` |
| P0-2 | Server-side pagination (25/page, `?page=`, look-ahead row for "Next", no count query) for the tenant catalogue and tenant quotations. Variants and delivery state are loaded only for the page. Exports stay full-set (they use the unpaged functions). | `saas/tenant_admin.py`, `platform_admin/services/{catalogue,quotations}.py`, `routes/tenant_dashboard.py`, templates |
| P0-1 (part) | Inbox row-count query no longer runs the latest-message lateral unless a text search needs it; unread badge and "unread" filter use `EXISTS` (stops at first waiting message) instead of counting all. Semantics are identical. | `platform_admin/services/customers.py` |
| P1-3 (part) | Inbox poll backs off 3 s -> 10 s after ~30 s without change; resets on change, tab focus, key or pointer activity. Hidden tabs still do not poll. | `platform_admin/static/inbox.js` |
| P1-7 (part) | **Current (r5):** `--threads ${GUNICORN_THREADS:-1}` (default = gunicorn's sync worker, exactly as before T1026), `--workers ${WEB_CONCURRENCY:-2}`, `--keep-alive 5`, timeout unchanged. Threads are opt-in and only together with `DB_POOL_MAX_IDLE` (see Revision 5 and the runbook). *Superseded: r0-r4 defaulted to 4 gthread threads.* | `Procfile` |

## Revision 1 additions

| Change | Detail |
|---|---|
| P1-1 connection reuse (opt-in) | `saas/db.py`: with `DB_POOL_MAX_IDLE=N` (default 0 = off, behaviour unchanged) `close()` on a connection from `connect()`/`connect_platform()` rolls back and parks the already role-verified connection for reuse. Keyed by (url, role) so `app_backend` and `saas_platform_admin` never mix; only idle (transaction status IDLE, autocommit off) connections are parked; idle list bounded per process; expired (`DB_POOL_MAX_AGE`, default 300 s) or dead (liveness `select 1`) connections are discarded and replaced. Tenant context is transaction-local so the rollback clears it. Bounds the connection ceiling to roughly `WEB_CONCURRENCY x GUNICORN_THREADS` active + `N` idle per worker. |
| Compression streaming guard | `platform_admin/compression.py` skips streamed (generator) responses; static-file passthrough is still compressed. Regression test added. |

**Current defaults (r5): `GUNICORN_THREADS=1`, `DB_POOL_MAX_IDLE=0`** - the pre-T1026 model. *Superseded r1 guidance:* the r1 text proposed starting with `GUNICORN_THREADS=4` and `DB_POOL_MAX_IDLE=2`; the r5 load test showed threads without reuse are harmful under load, so the only current guidance is the runbook step 2: enable both together, after checking the pooler limit, and roll back with `GUNICORN_THREADS=1` / `DB_POOL_MAX_IDLE=0`.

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

## Revision 3

**Why revision 2 did not clear review.** It changed tests and this report only, implemented none of
the outstanding scope, produced no measured before/after evidence, and returned `blocked`. The same
findings ("remaining scope", "evidence does not demonstrate targets", "not validated under load")
were therefore re-raised unchanged. Revision 3 ships code for two more roadmap items and measures
every changed query on the T1025 seed with a script that is committed and repeatable.

| Roadmap | Change | Files |
|---|---|---|
| P0-1 (step 2) | Unread badge and the "Unread" filter use a cheaper but **identical** predicate: "the newest message is inbound and no outbound message shares its timestamp" (one short backward walk of `messages_conversation_idx` per conversation) instead of "an inbound message is newer than the newest outbound one". Equivalent because `received_at` is NOT NULL and `direction` is constrained to inbound/outbound; on a timestamp tie outbound sorts first, matching `>`. | `platform_admin/services/customers.py` |
| P0-1 differential test | `UnreadPredicateDifferentialTests` runs the old and new production SQL on 1,500 randomized conversations (ties, inbound-only, outbound-only, empty) and requires identical results. Its SQL was executed here through `psql` on PostgreSQL 16: 1,501 conversations, 483 unread by both, **0 mismatches**. A separate 4,151-conversation randomized check also gave 0 mismatches (1,573 unread). | `tests/test_performance_t1026.py` |
| P1-4 | Tenant shell profile cache: one profile read serves the app-bar name **and** the display timezone (previously `_tenant_zone` read the profile on every inbox/list/booking render). Per-process, keyed by tenant id, display fields only (`name`, `timezone`), TTL 60 s (was 300 s for the name), failures never cached, bounded at 500 entries, lock-protected for `gthread`. The admin profile save invalidates it at once; a new app starts empty. Test: two inbox renders read the profile **once** (before: three reads). | `platform_admin/routes/tenant_dashboard.py`, `platform_admin/routes/__init__.py` |
| P0-2 budget | Budget tests from the implementation plan: catalogue with 3,000 products and quotations with 5,000 rows each render under 100 KB of HTML. | `tests/test_performance_t1026.py` |
| Evidence tool | `scripts/perf_audit/measure_queries.py`: loopback-only, runs as `app_backend` (forced RLS) in the seeded tenant, imports the shipped unread predicate, reports p50/p95/max of PostgreSQL execution time. Needs only `psql`. | `scripts/perf_audit/measure_queries.py` |

### Measured evidence (r3, loopback PostgreSQL 16.15, T1025 seed: 20k conversations, 600k messages, 5k quotations, 3k products; 20 runs after one warm-up)

Server-side statement time only (EXPLAIN ANALYZE), 2-core sandbox. Raw data:
`docs/performance/data/T1026_r3_query_timings.json`. Not production figures.

| Query | Before T1026 p50 / p95 | r0-r2 p50 / p95 | r3 p50 / p95 |
|---|---|---|---|
| Unread badge (`inbox_counts`) | 695.5 / 931.2 ms | 508.0 / 635.5 ms | **129.2 / 143.2 ms** |
| "Unread" filter rows | 628.9 / 802.7 ms | 773.1 / 933.2 ms | **103.0 / 115.1 ms** |
| Inbox row count, no search | 108.1 / 125.3 ms | 10.3 / 15.6 ms | 10.3 / 15.6 ms |
| Inbox page of 20 (not changed) | 107.4 / 120.8 ms | same | same |
| Tenant quotations query | 3.7 / 5.5 ms (all 5,000) | 0.1 / 0.2 ms (page) | 0.1 / 0.2 ms |
| Tenant catalogue query | 1.8 / 2.6 ms (all 3,000) | 1.8 / 2.4 ms (page) | same |

Note: r0's `exists` form made the "Unread" filter *slower* (629 -> 773 ms p50); r3 fixes that.

Rendered HTML, same fake data through the real routes and templates (base `7b45579` vs this branch):

| Page | Before (base) | This branch |
|---|---|---|
| Catalogue, 3,000 products | 1,487,867 B (25,315 B gzip) | **26,443 B** (3,866 B gzip) |
| Quotations, 5,000 rows | 3,378,633 B (179,326 B gzip) | **31,685 B** (4,921 B gzip) |

Against `05_PERFORMANCE_TARGETS.md`: list-page HTML <= 100 KB is **met**; the single-statement target
p95 <= 50 ms is **still missed** by the badge (143 ms) and the inbox page query (121 ms) at 20k
conversations. Closing that needs stored `last_inbound_at`/`last_outbound_at` columns (P0-1c,
migration 0065) - a schema decision for the owner, not taken here.

### Not done after r3

Superseded by "Status after r4" below.

## Revision 4

**Why revision 3 did not clear review** (score 62.9): (1) dynamic HTML was gzip-compressed although
pages carry the CSRF token next to attacker-influenced text (BREACH-class side channel); (2) the
50 ms statement target was still missed; (3) the report listed the shell-profile cache as both done
and not done; (4) scope and staging validation were open with no agreed split.

| Finding | Change in r4 | Files |
|---|---|---|
| Compression side channel | Compression is now **static assets only** (`/static`, app or blueprint). Every HTML page and JSON answer is left uncompressed; a response that sets a cookie is never compressed. Tests: a page with a secret and reflected input is not compressed and its length does not depend on the guess; the real login page (which contains `csrf_token`) is not compressed; static CSS still is. | `platform_admin/compression.py`, tests |
| 50 ms statement target (P0-1c) | **Migration 0065** `conversation_message_marks`: newest inbound / outbound message time per conversation, maintained by three deferred triggers on `public.messages`. The badge and "Unread" filter read the marks instead of `messages`; the inbox list picks its page from stored columns first and reads the newest message for those 20 rows only. Results are identical (below). | `db/migrations/0065_conversation_message_marks.sql`, `platform_admin/services/customers.py` |
| Safe before and after the migration | The code probes for the table (at most once a minute per process) and keeps the r3 queries while it is absent. `INBOX_MESSAGE_MARKS=0` forces the r3 queries without touching the database. | `platform_admin/services/customers.py` |
| Load validation tooling | `scripts/perf_audit/load_test.py` (standard library, GET-only, refuses production-looking and unconfirmed hosts): N open inboxes + navigation stream, p50/p75/p95, error rate, DB connection peak, pass/fail against the capacity targets. Smoke-tested against a local stub only; **not run against staging** (no access from this session). | `scripts/perf_audit/load_test.py` |
| Report contradiction | This section and "Status after r4" replace the old "Not done" list. | this file |
| Scope | Remaining items are follow-up tasks with acceptance criteria. | `09_T1026_SCOPE_SPLIT.md` |

### Migration 0065 design notes

* **Separate table, not columns on `conversations`.** A message insert holds only a KEY SHARE lock
  on its conversation. Writing the conversation row from a trigger would add a lock that conflicts
  with every other writer of that row (menu state, AI mode, attention) inside the dispatch
  transactions - a new lock-ordering edge against the `conversation_dispatch` counter, i.e. a
  possible deadlock between an inbound-processing transaction and a sender on the same chat. The
  marks row is locked only at COMMIT (constraint triggers, initially deferred) and by nothing else.
* **Consequence:** a mark is visible when the writing transaction commits, not before. The inbox is
  always read in another transaction, so the application cannot observe the difference.
* **Security:** RLS enabled and forced, one `app_backend` policy on `tenant_id =
  app.current_tenant_id()`, composite FK to `conversations (id, tenant_id)`, grants `select, insert,
  update` to `app_backend` only (no delete), Supabase-exposed roles revoked. The trigger function is
  SECURITY INVOKER with a pinned `search_path`; no definer function, no existing function replaced,
  no existing policy/grant/constraint/index changed. Derived timestamps only - no message content.
* **Data step:** a backfill writes one row per conversation that has messages, with
  `public.messages` locked against writes for the length of the migration transaction (4.7 s for
  600,000 messages on the 2-core sandbox), followed by a self-check that aborts on any difference.
* **Repair** (only if triggers were ever bypassed, e.g. `session_replication_role = replica`):
  re-run the backfill statement of the migration with `on conflict (tenant_id, conversation_id) do
  update set last_inbound_at = excluded.last_inbound_at, last_outbound_at = excluded.last_outbound_at`.
* **Not applied by this change.** It needs owner approval and the backup-first apply package, like
  0064. The order relative to the code merge does not matter (probe + fallback).

### Verified here (PostgreSQL 16.15, loopback, through `psql`)

* Migration applied to the seeded database; self-check passed; 20,000 marks for 20,000 conversations.
* As `app_backend` under RLS: mark absent inside the writing transaction and present after commit;
  another tenant and a session without tenant context see 0 rows; forging a mark for another tenant
  is refused by RLS; delete is refused (no grant); a rolled-back message leaves no mark.
* Update of `received_at`, moving a message to another conversation, delete, and deleting a
  conversation together with its new message in one transaction all leave exact marks.
* **Equivalence on 20,300 conversations** (2,647 waiting, timestamp ties, chats without messages,
  null `last_message_at`): the r3 statement and the r4 marks statement return the same rows in the
  same order with the same unread counts and previews for the views all / active / unread /
  attention (0 differences), and `inbox_counts` returns the same three figures.

### Measured evidence (r4; same seed + 300 empty chats + 3,000 extra inbound messages; 40 runs after one warm-up; p95 = nearest rank)

Server-side statement time only (EXPLAIN ANALYZE) on a noisy 2-core sandbox; three runs varied by
+-10 ms at p95. Raw data: `docs/performance/data/T1026_r4_query_timings.json`. Not production figures.

| Statement | Before T1026 p50 / p95 | r3 p50 / p95 | r4 + 0065 p50 / p95 | Target p95 <= 50 ms |
|---|---|---|---|---|
| Unread badge (`inbox_counts`) | 733.3 / 837.4 ms | 131.7 / 147.4 ms | **32.0 / 35.8 ms** | met |
| "Unread" filter rows | 660.5 / 725.4 ms | 131.8 / 139.2 ms | **19.4 / 22.3 ms** | met |
| Inbox row count, no search | 107.3 / 129.1 ms | 14.9 / 16.8 ms | 14.9 / 16.8 ms | met |
| Inbox page of 20 (first page) | 124.1 / 134.1 ms | 121.6 / 171.8 ms | **49.3 / 54.5 ms** | **missed by ~5 ms** |
| Inbox page 500 (offset 9,980) | - | - | 39.2 / 45.3 ms | met |

The first inbox page is at the edge of the target, not safely under it: it still sorts every
non-archived conversation of the tenant (18,300 rows) to find the top 20. Getting clearly under
50 ms needs an index-ordered scan (a stored sort key on the marks plus an index), which is follow-up
task T1026-F1 in `09_T1026_SCOPE_SPLIT.md`. Without migration 0065 the r3 figures apply.

### Tests (r4)

* `tests/test_performance_t1026.py`: 51 pass, 7 skip here (database classes; they run in CI).
  New: compression is static-only (+ BREACH length test), marks probe/caching/env switch, statement
  shapes with and without the marks, inbox uses page-first only with marks and no search, migration
  text guarantees, load-test guard; database classes for marks under RLS and with/without-marks
  result equality through the real services.
* `tests/test_migration_0065_path.py`: the migration through the real runner on the Supabase role
  model (non-superuser operator), PostgreSQL 16/17/18: clean apply + exact backfill + lock-down,
  re-apply no-op, additive (nothing existing changes), injected failure rolls back, behaviour as the
  application role, recompute and the documented rollback. **Cannot run in this session** (no
  PostgreSQL driver for Python, `initdb` refuses root); CI runs it.
* Full suite here, with an import-only stand-in for the missing driver: 1,848 passed; the failing
  set is the r2/r3 sandbox set plus the six new 0065 path cases (same `initdb` cause).

## Status after r4

| Item | Status |
|---|---|
| P0-2 pagination (tenant catalogue, quotations) | Done (r0) |
| P0-1 inbox count / badge / unread filter queries | Done (r0, r3); stored marks in r4 **pending migration 0065 approval** |
| P1-2 compression | Done for static assets (r0, narrowed r4); dynamic HTML deliberately not compressed |
| P1-3 poll backoff | Done (r0) |
| P1-4 tenant shell profile cache | Done (r3) |
| P1-7 threaded Gunicorn | **Opt-in since r5** (`GUNICORN_THREADS`, default 1 = the pre-T1026 sync worker). Load-tested locally in r5: threads help only with connection reuse - see "Revision 5" |
| P1-1 connection reuse | Implemented, **off by default** (r1); load-tested locally in r5 (with threads: page p95 34 ms vs 2.0 s); production pooler limit still to check before enabling |
| Statement p95 <= 50 ms at 20k conversations | Met for badge, unread filter, count; first inbox page ~5 ms over (with 0065) |
| Staging load test, p75 page / field metrics | **Local load test done (r5)**; staging not possible: the isolated staging database predates migration 0046 - T1026-F2 keeps the staging run |
| P1-6, P1-5, P1-8, admin pagination, CSS/JS split, web-vitals | **Not done** - follow-up tasks F3-F8 |
| Staging / production deployment | Not done; requires explicit owner approval |

## Measurements from earlier revisions (synthetic, local)

* Static assets, raw -> gzip level 5: `app.css` 58,471 -> 13,333 B; `inbox.css` 15,085 -> 3,775 B;
  `inbox.js` 12,287 -> 3,955 B; `shell.js` 9,923 -> 3,128 B.
* r3 statement timings and rendered HTML weights: see "Revision 3" above.
* No end-to-end p95/p75 figure is claimed anywhere in this document.

## Production runbook (requires explicit approval; do not auto-deploy)

1. Deploy to staging first. Check `Content-Encoding: gzip` on `/static/app.css`, and that an HTML page
   and `/inbox/updates` have **no** `Content-Encoding`. If Railway's edge already compresses static
   files, set `HTTP_COMPRESSION=0`.
2. **Threads and connection reuse go on together or not at all** (r5 measurement: 4 threads
   without reuse made page p95 10x worse under load; with `DB_POOL_MAX_IDLE=2` it was 34 ms).
   The shipped default is `GUNICORN_THREADS=1`, `DB_POOL_MAX_IDLE=0` (exactly the pre-T1026 model).
   To enable: confirm the Supabase pooler client limit, check that
   `WEB_CONCURRENCY x (GUNICORN_THREADS + DB_POOL_MAX_IDLE)` plus the workers' own connections stays
   under 70 % of it, then set `GUNICORN_THREADS=4` and `DB_POOL_MAX_IDLE=2` in the same change and
   watch p95 and the connection count for 30 minutes (`scripts/perf_audit/load_test.py` against
   staging once staging is current, T1026-F2). The app logs a startup warning if threads are on
   without reuse. Roll back with `GUNICORN_THREADS=1` and `DB_POOL_MAX_IDLE=0`.
3. Verify catalogue/quotations paging with a tenant that has > 25 rows and that XLSX/PDF exports are unchanged.
4. Migration 0065 (separate approval): back up, apply with the normal runner in a quiet minute
   (message writes wait while it runs), then check the inbox, the badge and the "Unread" chip.
   Switch back instantly with `INBOX_MESSAGE_MARKS=0`; remove with the statements in the
   migration's ROLLBACK NOTE (as a new forward migration).
5. Rollback of the code: `git revert` the merge, or set `HTTP_COMPRESSION=0`, `GUNICORN_THREADS=1`
   and `INBOX_MESSAGE_MARKS=0` without a redeploy of code.

## Revision 5 (owner escalation follow-up, 2026-12-12)

Changes, in response to the r4 review:

1. **Data integrity (marks invariant).** The invariant of `conversation_message_marks` is now
   stated precisely and enforced by the migration self-check and by tests: a conversation with
   messages has an exact row; a row whose conversation has no messages left has **both marks
   NULL**. Such a row is kept rather than deleted on purpose: `app_backend` has no DELETE on the
   table (so the application can never remove a mark) and the recompute runs as the writing role,
   which may be `app_backend` (it can UPDATE messages). A NULL/NULL row reads exactly like a
   missing one (the waiting predicate is false; `greatest()` ignores NULLs in the sort key);
   `test_c06` now proves both, plus re-marking after a new message. 0065 path tests: 18 passed
   locally on PostgreSQL 16/17/18.
2. **Operational reliability (threads / connection reuse): measured, and the default changed.**
   The isolated staging database predates migration 0046, so the code cannot run there without a
   separate decision to apply 0046-0064; instead the load test ran on a production-like LOCAL
   stack (Docker; PostgreSQL 16 with all 65 migrations; gunicorn with 2 workers on the branch code;
   2 CPUs for the database and 2 for app + load client). Raw results:
   `data/T1026_r5_load_local.json`. Synthetic and local, not staging or production.

   | Load (60-120 s) | Config | Page p95 | Poll p95 | Errors | DB conn. peak |
   |---|---|---|---|---|---|
   | Small tenant, 100 inboxes + 20 nav/s | 1 thread (pre-T1026) | 1,962 ms | 533 ms | 0 % | 3 |
   | | 4 threads, no reuse (r4 default) | **19,994 ms** | 19,836 ms | 0 % | 9 |
   | | 4 threads + `DB_POOL_MAX_IDLE=2` | **34 ms** | 16 ms | 0 % | 5 |
   | Large tenant (20k conv.), 10 inboxes + 2 nav/s | 1 thread | 202 ms | 69 ms | 0 % | 2 |
   | | 4 threads, no reuse | 169 ms | 45 ms | 0 % | 3 |
   | | 4 threads + reuse | 144 ms | 24 ms | 0 % | 5 |
   | Large tenant, 100 inboxes + 20 nav/s | all three | > 24 s (saturated) | | 0-87 % | 3-9 |

   Conclusions: threads without reuse are harmful under load (every thread opens fresh
   connections); threads with reuse were the best configuration in every run; 2 CPUs cannot serve
   the full capacity target on a 20,000-conversation tenant in any configuration (CPU-bound page
   work; follow-ups F3/F4 reduce it). **Therefore r5 ships threads OFF by default**
   (`--threads ${GUNICORN_THREADS:-1}` with no forced worker class: gunicorn's sync worker exactly
   as before T1026), keeps reuse off by default, and the runbook enables both together after the
   pooler limit is checked. A startup warning is logged if threads are enabled without reuse.
3. **Scope.** The owner confirmed the Stage 1 split on 2026-12-12 (see top). The first-inbox-page
   statement target (p95 50 ms; 54.5 ms measured with 0065) is NOT claimed as met; it stays with
   T1026-F1.
