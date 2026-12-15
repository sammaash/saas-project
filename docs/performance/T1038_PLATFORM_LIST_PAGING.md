# T1038 - platform lists paged inside the database (migration 0069)

Follow-up to T1031 (`docs/performance/11_F6_REPORT.md`). Migration `0069_platform_list_paging.sql` adds
paged **overloads** of `app.platform_list_tenants` and `app.platform_list_operational_alerts`
(old signatures kept) plus two indexes in the list order. `saas/platform.py` calls the new overloads;
`ALERT_FUNCTION_CAP` and the "limited to 1000 alerts" notice are gone, so every alert is reachable
with Older/Newer. **The migration is not applied by this task.**

Tenant side (T1027) is unchanged: `saas/paging.py` now holds `TENANT_DEFAULT_PAGE_SIZE` (25),
`TENANT_MAX_PAGE_SIZE` and `page_number_arg`; the tenant dashboard uses them. The admin keyset default
(50) stays separate, so only constants and the argument parser are shared.

## EXPLAIN (ANALYZE, BUFFERS) evidence

Throwaway local PostgreSQL 16, migrations 0001-0069 applied, then seeded with 2,000 fake tenants and
6,000 fake alerts (every 7th resolved; 3 severities). Plans were captured from *inside* the function with
`auto_explain` (`log_analyze`, `log_buffers`, `log_nested_statements`), page size 50 (limit 51), as the
platform-admin role. `rows examined` = rows the list index scan returned (plus `Rows Removed by Filter`).

| Call | rows examined | seq scans of tenants/alerts | shared buffers hit |
|---|---|---|---|
| tenants, first page (`status = draft`) | 51 (+2 filtered) | 0 | 263 |
| tenants, deep page (cursor at row 1,500) | 51 | 0 | 263 |
| tenants, deep page, Newer (backward) | 51 | 0 | 264 |
| alerts, first page (unresolved) | 51 | 0 | 5 |
| alerts, deep page (unresolved, cursor at row 4,000) | 51 | 0 | 12 |
| alerts, `state=open`, first / deep | 51 / 51 | 0 | 5 / 12 |

The tenants buffer count is dominated by the per-row counts (51 rows x 5 small lookups), which run only
for the page's rows. A deep page costs the same as the first page. The alert tenant name is a primary-key
lookup per page row (`tenants_pkey`, 51 loops), not a join of the whole table.

Shape of the deep tenants page (from the log):

    Limit (actual rows=51)
      -> Append
           -> Limit -> Index Scan using tenants_list_order_idx   (actual rows=51)   created_at < cursor
           -> Limit -> Index Scan using tenants_list_order_idx   (actual rows=0)    same created_at, name > cursor
           -> Limit -> Index Scan using tenants_list_order_idx   (actual rows=0)    same created_at+name, id > cursor
    (the "no cursor" branch is gated by a one-time filter and is skipped)

Known limit: `state = open` / `acknowledged` share one side of the index, so a cursor deep inside a
group in which the other state is common skips those rows with a filter (not a seq scan). The default
(unresolved) and `resolved` views read exactly one side.

## Rollback

See the note at the top of the migration (drop the two new overloads and two indexes in a new forward
migration; the application then needs the previous release).
