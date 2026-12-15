# Plan tiers (T1032)

Starter / Growth / Business gate features and meter monthly usage. **Off by default.**

## Rollout switch

`PLAN_ENFORCEMENT` (env). Unset, `0`, `off`, `no` = OFF: every page and worker behaves exactly as
before, plan limits are not shown, and usage is still counted (when migration 0066 is present).
`1`/`true`/`yes`/`on` = ON. The app runs with 0066 absent: nothing is limited, counters are off.

## The matrix (owner-approved 2026-12-14)

| | Starter (KES 2,900) | Growth (7,500) | Business (18,000) |
|---|---|---|---|
| AI replies / month (soft) | 1,000 | 5,000 | 15,000 |
| Seats (hard cap on adding) | 2 | 5 | 15 |
| Catalogue products (hard cap on adding) | 50 | 500 | unlimited |
| Booking specialists (hard cap on adding) | 3 | 5 | 15 |
| Bookings / month (soft) | 150 | unlimited | unlimited |
| Broadcast recipients / month (soft) | off (0) | 2,000 | 10,000 |
| Quotations (+PDF, resend) | locked | yes | yes |
| Message templates (create/submit) | locked | yes | yes |
| Broadcasts | locked | yes | yes |
| Automations (quotation follow-ups, restock) | locked | yes | yes |
| Booking advanced (staff alerts, daily schedule, follow-up/rebook, Insights, own-calendar) | locked | yes | yes |
| Bot quality (evaluate, view) | locked | yes | yes |
| Bot quality compare | locked | locked | yes |
| Lead qualification (scores, facts with quotes, stages; off until `LEAD_QUALIFICATION_ENABLED`, see `LEAD_QUALIFICATION.md`) | locked | yes | yes |
| Inbox, handover, customers, catalogue, bookings core, booking reminders (confirmation/24h/2h), Bot Studio, WhatsApp connect, Settings | yes | yes | yes |

Extra AI replies are KES 600 / 500 / 400 per 1,000 (display only: billing is manual, there is no
charging code). A tenant with no live subscription is treated as Growth; migration 0066 also
inserts an active, founding (30% off for 12 months, display only) Growth subscription for every
tenant that has none.

## Where it lives

* `saas/plans.py`: definitions, `plan_allows(tenant, feature)`, `plan_limit(tenant, key)`, hard caps.
* `saas/usage.py`: counters (`tenant_usage_events`, UNIQUE per tenant/metric/event key, month in the
  tenant's timezone), soft-limit states.
* `platform_admin/plan_gate.py`: endpoint -> feature table; the check runs in the tenant auth guard
  for every tenant route (GET and POST), after the membership check. A gated route answers
  200 with the "Available on <plan>" screen. A plan lookup failure answers 503 (fail closed).
* Workers gate in their own stop-reason check (it runs again under the dispatch lock): quotation
  follow-ups, restock, booking follow-up/rebook, staff alerts and daily schedule, broadcasts. The
  row is settled `skipped` with reason `plan_not_included`, and logged. Restock is settled the same way: the
  notification is `skipped` (`plan_not_included`), its subscription is closed as `cancelled` (the status check has no
  `skipped` value) with a `skipped` audit event, and an upgrade later never revives it into a send.
* Counting: AI reply = one per answered inbound message id; booking = booking id; broadcast
  recipient = recipient id (when sent). Retries and duplicate webhooks cannot double count.

## Downgrade

Nothing is deleted. A gated feature shows the upgrade screen on every route (data is kept and
returns on upgrade). Over-cap seats, products and specialists stay as they are; only NEW ones are
refused. Scheduled sends for gated features are skipped and logged.

## Migration 0066

Additive (new table, three nullable/defaulted `subscriptions` columns, plan rows by code, backfill).
Not applied by this change. See the header of `db/migrations/0066_plan_tiers.sql`.
