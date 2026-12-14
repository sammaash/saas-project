# 11. T1026-F4 (T1030): refresh only the changed parts of an open chat

**All figures are LOCAL and SYNTHETIC**: a throwaway PostgreSQL 16 on the same machine, the Flask
test client, fake data only (the T1025 large seed, 20,000 chats, built with
`scripts/perf_audit/seed_large_tenant.py`). Zero network latency to the database. No migration, no
schema change, nothing deployed, no message sent.

## What changed

* `GET /t/<tenant>/inbox/fragment` (`inbox_fragment`, `platform_admin/routes/tenant_dashboard.py`).
  Query: `c` (open chat) plus the page's own `q`, `status`, `view`, `page`, `before`.
* **ETag / 304.** The ETag hashes the activity signature (the same `inbox_signature` the old marker
  endpoint used), the open chat, the filters, the sending switch and the role. The client sends it
  as `If-None-Match`. A match answers `304` with an empty body: no context is built and no template
  is rendered (test: `jinja2.Template.render` is patched to fail).
* **One connection.** `authz.member_required_shared` runs the membership check
  (`app.my_tenant_membership`, under the server-verified user id) on the same read-only connection as
  the tenant reads (`shared_tenant_scope(..., user_id=...)`). Same rules as `member_required`:
  session, active membership re-checked every request, 403 for strangers, 503 when the database
  cannot answer. The opening chat's id is checked with `conversation_exists` (tenant-scoped), so a
  foreign id is a 404 even when the ETag matches.
* **Only what changed.** `templates/tenant/_inbox_regions.html` renders the regions once
  (count, chips, archived link, chat list, header, message log, composer zone, placeholder). The full
  page embeds them and the fragment returns them, so both show the same markup. Each region has a
  content hash (CSRF mask ignored); the browser sends the hashes it shows (`X-Inbox-Have`) and the
  server leaves out equal regions. Inside the chat list and the log every row, message and day
  divider carries `data-k` (a hash of its markup); the browser sends the ones it holds
  (`X-Inbox-Keys`) and the server answers `<i data-k data-same>` for those. The browser rebuilds the
  list from held nodes plus the new ones. A held node that has gone missing makes it ask for
  everything next time.
* **Not rendered for a fragment:** the shell, the badge, the bookings tab, the info panel (consent,
  identifiers) and the app-wide template context processors (they read the business name, bookings
  tab and unread badge). The page's data (`_inbox_context`) is the same function as the full page's.
* `static/inbox.js` polls the fragment instead of the marker and then the whole page. Kept: scroll
  position, "New messages" button, typed composer text (the composer is replaced only when its kind
  changes), back-off (3 s to 10 s) and reset, session-ended handling (401/403, a redirect, or any
  answer that is not the fragment), paged-back `?before=` views (the log is left alone).
* The old `GET .../inbox/updates` endpoint and the page without JavaScript are unchanged.

## Measured (`scripts/perf_audit/measure_fragment.py`, T1025 seed, owner of the large tenant)

Raw output: `data/T1030_fragment_measure.json`. The chat is the busiest seeded one (35 messages).

| Request | Status | Bytes | Connections | Statements |
|---|---|---|---|---|
| Full page, open chat | 200 | 54,956 | 2 | 40 |
| Poll, nothing changed | 304 | 0 | **1** | 10 |
| Refresh after one new message and the chat moving to the top (browser holds the page) | 200 | **2,016 (3.7% of the page)** | **1** | 29 |
| First fragment from a browser that holds nothing | 200 | 37,164 (68%) | 1 | 29 |

The 30% target is met for a refresh: the typical change is a new message, which sends the new
bubble, the changed chat row and "same as yours" markers. A browser that has nothing yet (the first
fragment, which the page's own render makes unnecessary) gets the whole of the three dynamic regions.
Before this change every one of those refreshes downloaded and rendered the full 54,956 B page on
2 connections and 40 statements.

## Interpretation notes

* "No message content in a poll or fragment response unless that chat is open": the **message log**
  is only ever returned for the open chat (`?c=`, same tenant). The chat list keeps the one-line
  preview of each chat that the full page shows to the same authorised member; a `304` carries no
  body at all, and the no-chat fragment has no log. A member of another tenant gets 403 before any
  read; an unknown or foreign chat id gets 404.
* `staff_see_own_only` limits the bookings a staff member sees (the bookings card and its timeline
  chips). The fragment calls the same functions as the full page, and a test compares the row and
  message hashes of the fragment and the page for a staff user with the setting on.
* The ETag, like the old marker, does not cover time-driven display (relative times, the 24-hour
  window closing) or a booking changing: they refresh with the next change or the next page load,
  exactly as before.

## Tests (`tests/test_inbox_fragment.py`, real PostgreSQL, real RLS)

304 on one connection with no template rendered; a changed refresh on one connection; the ETag
changing with a new message and differing per view; fragment size at most 30% of the page (30-message
chat, 24 chats) with only the arrived message sent; the first fragment equal to the page (same row
and message hashes, same region hashes); no shell, layout, script or side panel; log only for the open
chat; foreign chat 404 (also with a matching ETag); other tenant and outsider 403; no or expired
session redirects to sign-in; malformed id 400; staff parity with `staff_see_own_only` on;
`Cache-Control: no-store` on 200 and 304; masked CSRF tokens (new mask per response, secret never
present, tokens accepted by the CSRF check, region hash independent of the mask); paged-back view
keeps its log; the page and the old marker endpoint work without JavaScript; pure helpers; and, when
Node and Playwright are installed, a real Chromium run proving the typed composer text survives a
refresh that brings in a new message without any whole-page download.
