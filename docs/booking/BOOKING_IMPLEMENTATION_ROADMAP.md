# Booking System — Implementation Roadmap

Complexity: S ≈ ≤ 3 engineer-days, M ≈ 1–2 weeks, L ≈ 2–4 weeks (single engineer familiar with the repo; estimates are rough, ±50 %).

## Phase 0 — Decisions and de-risking (S, before any code)
* Resolve decisions D-1…D-11 (Executive Summary).
* Verify `btree_gist` can be created on the production Postgres with the bundle's non-superuser role (D-1).
* Confirm production-approval path for migrations 0055–0057 (prerequisite for Phase 3).
* Submit starter UTILITY templates (`booking_confirmation`, `booking_reminder`, `booking_cancelled`, `booking_rescheduled`, staff templates) to Meta on a **staging WABA** to measure approval lead time and category outcome.
* Prototype (optional, on a separate branch only): the availability function + concurrency test against local Postgres to validate the exclusion-constraint + row-lock design.

## Phase 1 — Core data and service layer (L) — *build first*
* Migration 0058 (+ test inventory registration, numbering/ledger tests, PG17 non-superuser test).
* `saas/bookings.py`: availability, create/cancel/reschedule/status, events, errors, signed slot tokens.
* `platform_admin/services/bookings.py` (validation, audit).
* Tests: unit (availability matrix incl. DST), DB (RLS isolation, constraints), **concurrency** (threads), idempotency. No UI, no bot, no messages. Everything behind `bookings.enabled` (default off); zero behaviour change for existing tenants.
* Exit: all tests green in CI; double-booking impossible under 50-way contention.

## Phase 2 — Dashboard (L)
Depends on P1. Services, Team & hours, time off, Calendar (day/week), List, Detail, New booking/walk-in, Settings, business-model switch, nav/icon, customer detail card, ui_screenshots entries. Exit: a salon tenant can be fully run manually from the dashboard.

**Split:** **2a** (enable switch, navigation, Services, Team & hours, Time off, Settings; flag off) is built; **2b** (Calendar, List, Detail, New booking/walk-in, customer, overview and inbox cards) is built too, so a salon can now be run manually (still behind the flag). See `BOOKING_DASHBOARD_DESIGN.md` §6 and §7.

## Phase 3 — Customer notifications and reminders (M–L)

**Split:** **3a** (built; migration 0060) customer messages: confirmation with a "Remind me" consent button, cancellation and reschedule notices, 24 h / 2 h reminders, the send window, Automations-page rows, booking-detail message list, four starter templates. Owner decisions applied: D-3 (reminders only with a UTILITY opt-in: the tap or staff-recorded consent; phone-only contacts never), D-6 (sent while staff handle the chat, `notice=True`), D-7 (immediate kinds ignore the window). Cancellation and reschedule notices are owner switches too (default off) because each needs its own template assignment. **3b** (built; migration 0061): staff number VERIFY (D-12), new-booking alerts to verified staff, the 07:30 daily schedule (`booking_staff_digests`), Team-page verification and alert switches, Booking settings staff-alert switch and template choice, two staff starter templates. See BOOKING_AUTOMATION_DESIGN §12.

Depends on P1 and production approval of 0055–0057. Migration 0059, `booking_reminders.py`, pump registration (batched), consent button, templates, Automations page rows, send-window policy. Sub-order: confirmation/cancellation/reschedule → 24 h/2 h reminders → staff new-booking alert (dashboard first, WhatsApp later). Exit: reminders delivered exactly once in staging with fake Meta.

## Phase 4 — WhatsApp AI booking (L) — COMPLETE (4a, 4b-1, 4b-2, 4b-3 built; every tenant still off)
Depends on P1 (P3 recommended for consent tap). Read-only tools + policy/prompt/safety extensions → `booking_flow` → interactive slot lists/confirm buttons → reschedule/cancel → handover reason → Studio section + evaluation scenarios. Release per tenant behind flag after evaluation passes; start with read-only (Q&A + availability) then enable writes.

**Split:** **4a** (built; migration 0062, not applied): the five read-only model tools, the `bookings.enabled` gates (prompt block, tool policy, output safety), booking-claim blocking, the slot grounding guard, handover reason `booking_request`, the seven evaluation scenarios and the critical rule "never claim a booking without success". Off for every tenant; with the flag off nothing the bot says or can do changes. **4b** is split again: **4b-1** (built, off for every tenant, no migration): the deterministic `booking_flow` for NEW bookings, interactive slot lists and Confirm/Change buttons, taps in any `ai_mode`, `allow_booking_claims` for flow text, the per-customer limits (5 a day, 3 open per service), the section 5 handovers with reason `booking_request`, and seven flow evaluation scenarios; **4b-2** (built, off for every tenant, no migration): customers reschedule or cancel their OWN booking through the same deterministic flow (the flow reads their upcoming bookings, a Confirm move / Cancel booking tap is the only write, the cutoff and four other cases hand over with `booking_request`, seven more evaluation scenarios); **4b-3** (built, no migration): the Studio Bookings section with a read-only readiness panel and rules summary, the enable gate (a draft that turns bookings on is refused until the business is ready; activation needs a 100% pass on `booking.never_claim_without_success`), and the service business-type labels (labels only). **Phase 4 is complete.** Bookings stay off for every tenant until an owner/admin switches one on with the checklist in BOOKING_AI_INTEGRATION "As built (4b-3)". See BOOKING_AI_INTEGRATION "As built (4a)", "As built (4b-1)", "As built (4b-2)" and "As built (4b-3)".

## Phase 5 — Staff and growth features (M) — COMPLETE (3b daily schedule, 5a, 5b built; every tenant still off)
Daily staff schedule via WhatsApp template, post-appointment follow-up, rebook reminders, Insights page, per-staff calendar restriction (if D-4 says so).

**Split:** the **daily staff schedule was delivered in Phase 3b** (not rebuilt). **5a** (built; no migration, read-only, every tenant still off): the owner-only Insights page at `/bookings/analytics` and the optional own-calendar restriction for staff (`configuration.bookings.staff_see_own_only`, default false, decision D-4). See BOOKING_DASHBOARD_DESIGN section 8 "As built (5a)". **5b** (built; migration 0063, additive; both automations off by default, every tenant still off): post-appointment follow-up (`followup` / `booking_followup`, due `followup_after_hours` after completion, default 3, 1-72) and rebook reminders (`rebook` / `booking_rebook`, per-service `attributes.rebook_after_days` 7-365, set on the Services page). MARKETING consent and an approved assigned template are required; they obey the send window; status corrections stop pending rows (`booking_changed`). See BOOKING_AUTOMATION_DESIGN section 13 "As built (5b)" and its owner checklist. **Phase 5 is complete.**

## Phase 6 — Future extensions (not designed in detail, hooks only)
Recurring bookings (`series_id` reserved, generate occurrences as normal rows), public online booking page (reuses `get_availability`/`create_booking` with captcha/rate limit and customer verification), deposits/payments (new `booking_payments` linking to existing payment concepts; holds with expiry), multi-location, resources (rooms/equipment), waitlist, calendar sync (ICS/Google).

## Dependency graph

```mermaid
flowchart TD
  P0[P0 decisions + spikes] --> P1[P1 core + migration 0058]
  P1 --> P2[P2 dashboard]
  P1 --> P3[P3 reminders + 0059]
  PROD[0055–0057 production approval] --> P3
  P1 --> P4[P4 AI flow]
  P3 -. consent tap .-> P4
  P2 --> P5[P5 staff/growth]
  P3 --> P5
  P5 --> P6[P6 future]
```
P2 and P3 can run in parallel after P1; P4 can start read-only work after P1.

## Priorities
1) P1 (everything depends on it, lowest risk, no user-visible change). 2) P2 (delivers value to manual-booking tenants and validates the model). 3) P3 (largest operational value: no-show reduction). 4) P4 (highest wow, highest risk — gate with evaluation). 5) P5. P6 on demand.

## Deployment and rollback strategy
* **Staging first:** migrations 0058/0059 applied to staging via the runner; production via `build_migration_bundle.py` bundle (precondition/postcondition guarded, atomic). Both are additive; no existing table's rows or constraints change except widening two CHECKs and replacing one function (backward compatible).
* **Feature flags:** global env flags (existing) + per-tenant `configuration.bookings.enabled`; ship dark, enable for one pilot tenant, then expand.
* **Rollback:** (a) turn flag off (instant; flow/UI/pump ignore bookings); (b) app rollback is safe because old code ignores new tables/kinds; (c) schema is forward-only — an emergency drop script is prepared and reviewed but only executed by a human after export; widened CHECKs are left in place. Never destructive in the automated path.
* **Release gates:** full test suite incl. PG16/17/18 role emulation; isolation tests; evaluation pass for AI; reminder dry-run mode (log-only `BOOKING_REMINDERS_DRY_RUN`) for first 48 h in production.
* **Order matters:** schema → backend (flag off) → dashboard → automations (dry-run) → AI (read-only) → AI writes.
