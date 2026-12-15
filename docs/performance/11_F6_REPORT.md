# 11. T1031 (F6): platform-admin lists in pages

Scope: roadmap P0-2, admin half. No migration. Tenant-side paging (T1027), sending rules, consent and
the CSRF code are untouched.

## What changed

| Admin list | Before | Now |
|---|---|---|
| `/tenants` | every tenant | keyset page, status filter kept in the links |
| `/alerts` | first 200, no way to see the rest | keyset page cut from the database function's result (the function caps itself at 1,000; the page says so when it is hit) |
<!-- T1038: superseded - migration 0069 pages inside the database and the 1,000 cap no longer applies; see T1038_PLATFORM_LIST_PAGING.md -->
| `/tenants/<id>/customers` | offset pages, one link per page (146 KB at 20k customers) | keyset page, search in SQL, Newer / Older |
| `/tenants/<id>/conversations/<id>` | offset pages, numbered links | keyset page on `(received_at, id)`, Earlier / Later |
| `/tenants/<id>/catalogue` | every product with every edit form (14.4 MB at 3k) | keyset page; search, status and category run in SQL; the edit form is rendered only for a product opened with `?open=<id>` that is on the current page (an off-page id is never added to the page; the page offers a "Find it to edit" link) |
| `/tenants/<id>/quotations` | every quotation (1.6 MB at 5k) | keyset page |

One helper does the paging for all of them: `saas/paging.py` (page size 50 by default, at most 200, from
`?page_size=`; one extra row tells whether another page exists; the cursor is an opaque `?cursor=`).
Every link keeps the current filters, search and page size. A malformed cursor (bad encoding, wrong key count or types) is a 400; a well-formed hand-made cursor just starts the page at that position, still inside the tenant.
It uses the same "fetch one extra row" rule as the tenant-side pages. The tenant-side helper
(`TenantAdmin.list_catalogue(limit, offset)` with `LIST_PAGE_SIZE = 25`) is `limit/offset`, which cannot give the
keyset stability the acceptance criteria ask for, and the task fixes a 50 / 200 size rule against the tenant's 25.
So the admin side extends the same layer instead of copying it: the keyset catalogue page and the tenant
`limit/offset` page now share one variant loader (`TenantAdmin._attach_variants`), and the tenant pages are
otherwise unchanged. `saas/paging.py` is the only keyset code; it is not duplicated per list.

## Order and tie-breaks

`id` is added as the last sort key so every order is total (keyset needs that). Visible order is unchanged
except among rows that tie on every earlier key (for example two customers created in the same
microsecond), which are now ordered by `id`.

## Index that would help (not added: no migration)

* `products (tenant_id, sort_order, name, id)`: the catalogue page currently sorts the tenant's products
  and takes the first 51 (a top-N sort, bounded output but reads the tenant's rows). The existing
  `(tenant_id, is_active, sort_order, name)` index cannot serve an order that ignores `is_active`.
* `app.platform_list_tenants` and `app.platform_list_operational_alerts` are the only authorised read path:
  the platform role has no table privilege on `operational_alerts` (migration 0052 revokes it) and the
  functions are `security definer` with `require_platform_admin()`. They build their full result inside
  PostgreSQL before the page is cut (one page reaches Python). Pushing the keyset predicate and `LIMIT`
  into them needs a migration, which this task forbids. Proposed follow-up migration (not applied): add
  optional `p_after_*` cursor parameters and `p_limit` to both functions, and for alerts raise the 1,000 cap
  (index: `operational_alerts (state = 'resolved', severity, last_seen_at desc, id)` is not needed at
  today's volumes). Until then the alerts page is limited to the function's 1,000 rows and says so.

## Evidence

`tests/test_admin_paging_t1031.py` (see the engineer report for the run).

## Exports

Raw byte equality cannot hold between two separate requests: the .xlsx writes its creation time in
`docProps/core.xml` (and zip entry times), and a PDF writes `/CreationDate` and a random `/ID`. The tests
therefore compare every .xlsx part byte for byte (only the two timestamps in `core.xml` removed), and compare the
PDF byte for byte with reportlab's `invariant` mode on. The export code is untouched.

## Revision 3 notes

- **Cursors are not signed.** The cursor only carries sort-key values and every query stays tenant-scoped, so a hand-made, well-formed cursor can only move the window inside rows the admin may already see. The contract is now "malformed cursor -> 400"; a test covers a forged well-formed cursor (200, no other-tenant rows).
- **Exports:** the .xlsx test freezes the clocks the format depends on and compares the whole archive as raw bytes; the PDF is raw-byte compared with reportlab's `invariant` mode.
- **Owner decisions still open (need a migration, which this task forbids):** push the keyset/limit into `app.platform_list_tenants` and `app.platform_list_operational_alerts` (removes the 1,000-alert cap and makes those two queries DB-bounded); and, if wanted, fold the tenant-side limit/offset catalogue helper (T1027, must stay unchanged here) and `saas/paging.py` into one helper in a follow-up.

## Owner waiver (2026-12-15)

The owner waived, for T1031 only: the 1,000-row cap on operational alerts; acceptance criterion 5
(in-database bound) for the businesses and alerts lists; and the "reuse the tenant-side paging helper"
constraint. These move to a follow-up task allowed one additive migration (cursor/limit parameters on
`app.platform_list_tenants` and `app.platform_list_operational_alerts`, old signatures kept; no alert cap;
one shared page-size rule in `saas/paging.py`). Criterion 5 holds as delivered for customers, messages,
catalogue and quotations.
