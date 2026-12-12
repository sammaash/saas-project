# 9. T1026 scope split

T1025 asked for the whole platform to be optimised and validated. T1026 delivers **Stage 1**
(`08_T1026_IMPLEMENTATION_REPORT.md`). The owner confirmed explicitly on 2026-12-12 (recorded in r5) splitting the rest into
the follow-up tasks below instead of holding one branch open. Each task ships alone (one PR, one
revert) and is done only when its acceptance criteria are evidenced, not described.

## What T1026 (Stage 1) is accepted against

1. Tenant catalogue and quotations render <= 100 KB of HTML at 3,000 / 5,000 rows (budget tests).
2. Unread badge, "Unread" filter and inbox count return the same results as before, proven by
   differential tests, and run faster on the T1025 seed (measured, script committed).
3. No dynamic response is compressed; static assets are.
4. Threads and connection reuse are both off by default; r5 measured them (threads only together with reuse).
5. Migration 0065 is reviewed as a file with tests; applying it is a separate owner decision.
6. Inbox polling backs off while nothing changes and resets on activity (P1-3; test
   `test_inbox_polling_backs_off_and_resets`).
7. The tenant shell profile cache serves the app-bar name and the display timezone from one read
   (P1-4): per tenant, display fields only, 60 s TTL, failures never cached, invalidated on a
   profile save (`ShellProfileCacheTests`, `ShellProfilePageTests`).
8. The startup warning for "threads on, connection reuse off" is logged, and the runbook rule is
   written down: enable `GUNICORN_THREADS` and `DB_POOL_MAX_IDLE` together, never threads alone,
   with the rollback values (`08_T1026_IMPLEMENTATION_REPORT.md`, runbook step 2;
   `test_threads_without_connection_reuse_are_warned_about_at_startup`).
9. The app works with or without migration 0065: the probe decides per process, and
   `INBOX_MESSAGE_MARKS=0` forces the old queries (`MessageMarksProbeTests`, the differential
   tests, `tests/test_migration_0065_path.py`).
10. The `conversation_message_marks` NULL/NULL invariant is evidenced: a conversation with
    messages has an exact row, a row whose messages are gone has both marks NULL and reads like
    a missing row (`test_c06` in `tests/test_migration_0065_path.py`; 0065 path tests 18 passed on PostgreSQL 16/17/18, r5).
11. CI is green.

Not part of the Stage 1 acceptance: every item in the table below.

## Follow-up tasks

| Task | Roadmap | Scope | Acceptance criteria | Needs |
|---|---|---|---|---|
| **T1026-F1** Inbox list under 50 ms | P0-1c | Stored sort key on `conversation_message_marks` (or an equivalent index-ordered path) so the first inbox page no longer sorts every conversation | `measure_queries.py` on the T1025 seed: inbox page p95 <= 50 ms with margin (<= 35 ms); row-for-row equality with the current statement on >= 20k conversations; migration path test on PG 16/17/18 | 0065 applied; migration approval |
| **T1026-F2** Staging load validation | P1-1, P1-7 | Run `load_test.py` on staging for threads off / threads on / threads + reuse | For each run: JSON kept in `docs/performance/data/`; page p95 <= 600 ms and error rate < 0.5 % at 100 open inboxes + 20 navigations/s; DB connection peak <= 70 % of the limit; chosen production values and rollback values written in the runbook | Staging access, a staging session, the pooler limit |
| **T1026-F3** One connection per open chat | P1-6 | Open-conversation read panels share one tenant transaction (savepoint per panel) | Query-count budget test: open chat <= 3 connections and <= 40 statements; each panel still degrades alone; cross-tenant ids still 404 | - |
| **T1026-F4** Inbox fragment refresh | P1-5 | Poll returns 304 / a list fragment instead of a full reload | Unsent composer text survives a refresh (existing tests); poll <= 1 connection; no message content in the poll response unless the chat is open and authorised | - |
| **T1026-F5** AI turns off the web worker | P1-8 | Design review first, then queue-backed model calls | Webhook acknowledged <= 1 s with a stub model that takes 10 s; dashboard p95 unchanged during the test; FIFO dispatch tests unchanged | Design approval |
| **T1026-F6** Admin dashboard pagination | P0-2 (admin) | Paginate the unbounded admin lists in `routes/__init__.py` | Each admin list <= 100 KB HTML at the T1025 seed; exports unchanged; bulk actions work on the visible page | - |
| **T1026-F7** CSS / JS splitting | - | Per-page bundles | JS + CSS per page <= 120 KB raw / 30 KB gzip measured by `measure_browser.js`; no visual diff in `ui_screenshots.py` | - |
| **T1026-F8** Field web-vitals | doc 7 | Collect LCP / INP / CLS from real sessions | p75 LCP, INP and CLS visible per page for 7 days; no personal data in the beacon | Monitoring decision |

## Targets that stay open until a follow-up closes them

| Target (`05_PERFORMANCE_TARGETS.md`) | Status after Stage 1 | Closed by |
|---|---|---|
| Single statement p95 <= 50 ms at 20k conversations | Met for badge / unread filter / count with 0065; first inbox page ~5 ms over | F1 |
| <= 2 DB connections per page | Not met on the open chat | F3 |
| Capacity: 100 inboxes + 20 nav/s, p95 < 600 ms | Not measured | F2 |
| Webhook ack <= 1 s | Not met by design | F5 |
| INP <= 200 ms (field) | Not measured | F8 |
