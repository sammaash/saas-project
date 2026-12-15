# T1038 - platform lists paged inside the database (migration 0069)

Follow-up to T1031 (`docs/performance/11_F6_REPORT.md`). Migration `0069_platform_list_paging.sql` adds
paged **overloads** of `app.platform_list_tenants` and `app.platform_list_operational_alerts`
(old signatures kept) plus four indexes in the list order. `saas/platform.py` calls the new overloads;
`ALERT_FUNCTION_CAP` and the "limited to 1000 alerts" notice are gone, so every alert is reachable
with Older/Newer. **The migration is not applied by this task.**

Tenant side (T1027) is unchanged: `saas/paging.py` now holds `TENANT_DEFAULT_PAGE_SIZE` (25),
`TENANT_MAX_PAGE_SIZE` and `page_number_arg`; the tenant dashboard uses them. The admin keyset default
(50) stays separate, so only constants and the argument parser are shared.

## EXPLAIN (ANALYZE, BUFFERS) evidence

Throwaway local PostgreSQL 16, migrations 0001-0069 applied, then seeded with 2,002 fake tenants and
6,000 fake alerts, **skewed on purpose**: 1,200 tenants are `suspended` and are also the *oldest*; 500
`active`, 300 `draft`. Alerts: 3,000 `acknowledged` (the newest), 1,000 `resolved`, 2,000 `open`
(older); three severities. Plans were captured from *inside* the functions with `auto_explain`
(`log_analyze`, `log_buffers`, `log_nested_statements`), page size 50 (limit 51), as the platform-admin
role. "rows" = rows the list-index scan returned (plus `Rows Removed by Filter`, which was 0 everywhere).

| Call | list index used | rows examined | seq scans of tenants/alerts | shared buffers hit |
|---|---|---|---|---|
| tenants, no filter, first page | `tenants_list_order_idx` | 51 | 0 | 327 |
| tenants, no filter, deep (row 1,500) | `tenants_list_order_idx` | 51 | 0 | 364 |
| tenants, `suspended`, first page | `tenants_list_status_order_idx` | 51 | 0 | 259 |
| tenants, `suspended`, deep (row 600) | `tenants_list_status_order_idx` | 51 | 0 | 364 |
| tenants, `suspended`, Newer | `tenants_list_status_order_idx` (backward) | 51 | 0 | 262 |
| alerts, unresolved, first | `operational_alerts_list_order_idx` | 51 | 0 | 9 |
| alerts, unresolved, deep (row ~1,400 of a severity) | `operational_alerts_list_order_idx` | 51 + 51 | 0 | 17 |
| alerts, `open`, first (2,000 open vs 3,000 acknowledged) | `operational_alerts_list_state_idx` | 51 | 0 | 8 |
| alerts, `open`, deep (row 300 of a severity) | `operational_alerts_list_state_idx` | 1 + 51 | 0 | 10 |
| alerts, `acknowledged`, deep (row 800) | `operational_alerts_list_state_idx` | 1 + 51 | 0 | 12 |
| alerts, `resolved`, deep | `operational_alerts_list_state_idx` | 1 + 51 | 0 | 10 |

The tenants buffer count is dominated by the per-row counts (51 rows x 5 small lookups), which run only
for the page's rows. A deep page costs the same as the first page. The alert tenant name is a primary-key
lookup per page row, not a join of the whole table.

Why the filtered cases are bounded: every filter is now a leading column of an index in the sort order
(`status` for tenants; `state` for an exact alert state; the resolved flag for `unresolved`/no filter), and
the function has one query branch per filter shape (`p_status is null` vs `= p_status`; exact state vs
flag), because a `p_x is null or ...` predicate cannot be indexed. In the first version of 0069 the
`open`/`acknowledged` views shared one side of an index and skipped the other state with a filter, and a
sparse tenant status was filtered after the sort; both are fixed.

The same guarantee is asserted by `tests/test_platform_list_paging_t1038.py::BoundedPlanTests`: it calls the
real functions on skewed data (a sparse status/state that is also the oldest, behind 2,000 common rows) and
checks per-transaction counters (`pg_stat_xact_user_tables`: heap rows fetched through indexes and seq
scans) stay within about one page. Dropping the new indexes makes four of those tests fail.

Caveat (planner, not the function): the planner's choice between the new ordered index and the older
single-column `tenants_status_idx` / `operational_alerts_open_idx` depends on statistics. For a sparse set of a few
hundred rows whose statistics are badly skewed it may pick the older index plus a small top-N sort; the
work is then bounded by that sparse set (it read 300 rows for a 600-row status in one trial), not by the
table. Once a status/state is larger than a few hundred rows the ordered index is chosen, as above.

## Rollback

See the note at the top of the migration (drop the two new overloads and four indexes in a new forward
migration; the application then needs the previous release).
