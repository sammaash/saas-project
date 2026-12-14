# 11. T1031 (F6): platform-admin lists in pages

Scope: roadmap P0-2, admin half. No migration. Tenant-side paging (T1027), sending rules, consent and
the CSRF code are untouched.

## What changed

| Admin list | Before | Now |
|---|---|---|
| `/tenants` | every tenant | keyset page, status filter kept in the links |
| `/alerts` | first 200, no way to see the rest | keyset page (the database function itself caps at 1,000) |
| `/tenants/<id>/customers` | offset pages, one link per page (146 KB at 20k customers) | keyset page, search in SQL, Newer / Older |
| `/tenants/<id>/conversations/<id>` | offset pages, numbered links | keyset page on `(received_at, id)`, Earlier / Later |
| `/tenants/<id>/catalogue` | every product with every edit form (14.4 MB at 3k) | keyset page; search, status and category run in SQL; the edit form is rendered only for the product opened with `?open=<id>` |
| `/tenants/<id>/quotations` | every quotation (1.6 MB at 5k) | keyset page |

One helper does the paging for all of them: `saas/paging.py` (page size 50 by default, at most 200, from
`?page_size=`; one extra row tells whether another page exists; the cursor is an opaque `?cursor=`).
Every link keeps the current filters, search and page size. A cursor the app did not produce is a 400.
It uses the same "fetch one extra row" rule as the tenant-side pages; it cannot reuse their
`limit/offset` helper because the acceptance criteria ask for keyset stability and a 50 / 200 size rule
(the tenant pages are 25 and offset-based, and stay as they are).

Exports (`catalogue/template.xlsx`, `quotations/<id>.pdf`) are untouched and ignore paging arguments.
Bulk actions (catalogue Show / Hide / Delete) act only on the ticked products; the page now says so
("Select all on this page"), the server still caps one request at 200 ids and scopes every id to the tenant.

## Order and tie-breaks

`id` is added as the last sort key so every order is total (keyset needs that). Visible order is unchanged
except among rows that tie on every earlier key (for example two customers created in the same
microsecond), which are now ordered by `id`.

## Index that would help (not added: no migration)

* `products (tenant_id, sort_order, name, id)`: the catalogue page currently sorts the tenant's products
  and takes the first 51 (a top-N sort, bounded output but reads the tenant's rows). The existing
  `(tenant_id, is_active, sort_order, name)` index cannot serve an order that ignores `is_active`.
* `app.platform_list_tenants` and `app.platform_list_operational_alerts` build their full result inside
  PostgreSQL before the page is cut (only one page reaches Python). A `limit/offset` or keyset parameter on
  those functions would need a migration; tenants and alerts are small tables today.

## Evidence

`tests/test_admin_paging_t1031.py` (see the engineer report for the run).
