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
| Automations (quotation follow-ups, restock, out-of-stock alerts and evening summary, Back in stock page) | locked | yes | yes |
| Booking advanced (staff alerts, daily schedule, follow-up/rebook, Insights, own-calendar) | locked | yes | yes |
| Bot quality (evaluate, view) | locked | yes | yes |
| Bot quality compare | locked | locked | yes |
| Lead qualification (scores, facts with quotes, stages; off until `LEAD_QUALIFICATION_ENABLED`, see `LEAD_QUALIFICATION.md`) | locked | yes | yes |
| Inbox, handover, customers, catalogue, bookings core, booking reminders (confirmation/24h/2h), Bot Studio, WhatsApp connect, Settings | yes | yes | yes |

Extra AI replies are KES 1,200 / 500 / 400 per 1,000 (display only: billing is manual, there is no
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

## AI pause at 150% (T1048, Plan Tiers v1.3 section 4)

AI replies stay soft up to **150%** of the plan's monthly limit; then the AI pauses for the month.

    paused  <=>  PLAN_ENFORCEMENT on
                 AND the plan's ai_replies_per_month is not unlimited
                 AND AI replies used this period >= floor(limit x 1.5) + extra AI replies this period

Starter 1,000 pauses at 1,500; Growth 5,000 at 7,500; Business 15,000 at 22,500. The factor is
`plans.AI_PAUSE_FACTOR`. The single check is `usage.ai_paused(tenant_id, url, now=None) -> PauseState`
(the period is the tenant's timezone month, like every other counter).

* **Where**: the inbound webhook, at the model step: after the conversation-mode check, consent
  handling, the human-request path and the deterministic booking / quotation / delivery flows,
  immediately before `_db_gate("pre_model")`. A paused tenant makes **no model call**. Bookings,
  quotations and delivery answers are not AI replies and are not changed.
* **When paused**: the inbound message is stored as always; the conversation gets the inbox alert
  with source `plan_limit` (`conversation_control.flag_plan_limit`; `ai_mode` is NOT changed, so the AI
  resumes by itself); the first time in the period the customer gets exactly
  `Thanks for your message. The team will reply shortly.` through `outbound_dispatch.dispatch_reply`
  (stored as a `system` message with payload `kind: plan_limit_pause`, `period`). Later messages send
  nothing. The pause message is not an AI reply and is not metered. The webhook event is
  `processed` with reason `ai_paused_plan_limit`.
* **Resumes** with no other action when the rule turns false: monthly reset, a plan change, or extra
  replies recorded.
* **Extra AI replies**: Samma admin tenant subscription page, "Add extra AI replies for this month"
  (1 to 100,000, reason required). Stored in `public.tenant_usage_extras` (migration 0071), additive,
  audit-logged (`usage.extra_ai_replies_added`, actor and reason). No charging: billing stays manual.
* **Fail open**: if the usage counters or the extras table cannot be read (0066 / 0071 absent, database
  error) the AI is not paused and one warning is logged per process. With 0071 absent the app runs, extras
  read as 0 on the screens and the form says "not available yet" (and the AI never pauses until 0071 exists).
* **Enforcement off** (default): `ai_paused` reads nothing and is always false; behaviour is as before.
* **Accepted overshoot**: concurrent messages near the threshold can each pass the check; there is
  deliberately no lock on the hot reply path.

Migration 0071 is additive (one table, RLS forced, `app_backend` select + insert, as 0066). Not applied
by this change.

## Plan Tiers v1.4 follow-ups (T1049)

All of this is gated by `PLAN_ENFORCEMENT` (default off), fails open when a counter cannot be read
(one warning per process), and needs no migration to run (migration 0072 is applied by the owner).

- **Broadcasts stop at 150%.** At `floor(limit x 1.5)` recipients used in the month
  (`plans.broadcast_stop_threshold`, the same single 1.5 factor as the AI pause) no further broadcast
  message is sent: queued recipients are skipped with `skip_reason = 'plan_limit'`, the broadcast
  finishes as `completed` with "Stopped: plan limit reached (150%)", and a new broadcast cannot be
  confirmed or scheduled. Extra AI replies do not raise it. A small overshoot from concurrent sends
  near the threshold is accepted (no locking on the hot path). Bookings are never refused; the
  dashboard shows an upgrade prompt at 150% of the bookings limit.
- **Starter extra replies** are KES 1,200 per 1,000 (Growth 500, Business 400). Display only.
- **Starter Meta message count** (Samma admin only, information): delivered or read outbound
  messages Samma's API sent in the tenant-timezone month, excluding coexistence app-sent and
  imported messages and failed ones. Warning at 2,000 or more. Nothing is blocked or sent.
- **WhatsApp numbers**: Starter 1, Growth 1, Business 2 (`whatsapp_numbers`). Only adding is blocked
  (admin connect and Embedded Signup, before any Meta call); only active WhatsApp channels count;
  pending, disabled or disconnected ones do not; reconnecting a number the tenant already has is never blocked. An Embedded Signup session that does not name the number is refused before any Meta call when the tenant is at its limit, unless the tenant has exactly one WhatsApp channel on that WABA with a stored phone number id; then Meta must return that same number or the session is refused before any registration or channel write.
- **Activity log CSV export** (Business, Samma admin only, POST + CSRF, audit-logged).
