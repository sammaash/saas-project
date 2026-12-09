# Booking & Appointment Management — Executive Summary and Engineering Handover

## What we are building and why
A **reusable, multi-tenant booking engine inside Samma** — not a separate app. Service businesses (salons, barbershops, clinics, dentists, therapists, consultants, lawyers, tutors, mechanics…) get services with duration/price, specialists with working hours and leave, real-time availability, conflict-free bookings, reschedule/cancel, reminders over WhatsApp, a calendar in the tenant dashboard, and an AI assistant that can answer and book — with **backend-verified truth only**. One engine serves all industries; differences are data (service `attributes`, tenant `business_model`), never code forks. Product-only tenants (today's Cindy Bakes-style businesses) are unaffected by default.

## What already exists (verified at `f20eae63`)
Multi-tenant Postgres with forced RLS and a repeatable migration pattern; customers/conversations/messages; owner/staff roles; WhatsApp send boundary (`dispatch_reply`), Meta template lifecycle and consent tables; an automation pattern (quotation follow-ups, restock) with claim-fenced, idempotent, audited sends and a pump thread; per-tenant timezone; a deterministic multi-step flow precedent (quotations); output-safety guardrails; Bot Studio draft/evaluate/approve; the tenant dashboard shell and design system. A starter `appointment_reminder` template exists but nothing uses it.

## What does not exist
Any booking/appointment/staff-schedule schema or code; a calendar UI; a business-model switch (only a free-text `business_type` nothing reads); a generic automation engine (only two hard-coded kinds); `btree_gist`/exclusion constraints; per-staff identity; a staff-WhatsApp path outside the 24 h window; the S6 FIFO worker is dormant; `docs/OUTBOUND_DELIVERY.md` is stale.

## What needs to change
* **New (build):** 7–8 tables (migration 0058), reminders + staff-digest tables (0059), `customers` identity columns (in 0058), `saas/bookings.py` core, dashboard module, `booking_flow` WhatsApp flow, `booking_reminders` automation module, tests.
* **Extend:** automation kind CHECKs and `automation_due_tenants()`, `automations.*` registries, `automation_pump`, `bot_config.SECTIONS`, `tool_policy`/`output_safety`/prompt, nav/icons, `WHATSAPP_BUSINESS_TYPES`, handover reasons.
* **Reuse unchanged:** tenancy/RLS helpers, send boundary, templates, consent, audit, validation, layout/CSS.

## Key architectural decisions (made; documented with trade-offs)
1. Single transactional core `saas/bookings.py` used by dashboard, bot flow and reminders.
2. Double-booking prevented by **three layers**: staff row lock + in-lock revalidation, a **GiST exclusion constraint** on `(tenant, staff, blocked range)`, and idempotency keys; optimistic `version` for edits.
3. Local wall-clock working hours, UTC instants, `zoneinfo`; buffer = `buffer_after` only.
4. Separate `booking_services` (not product variants), `booking_staff` (not generic resources); config in `tenant_settings.configuration` (`business_model`, `bookings`).
5. AI: **read-only model tools + deterministic write flow with button confirmation**; platform authors every booking claim; signed slot tokens; new grounding guard.
6. Reminders: copy-and-adapt the audited quotation pattern (not a generic engine rewrite), booking-specific send window, batched pump, new anchor per reschedule for dedupe.
7. Dashboard: one "Bookings" module with Calendar/List/Services/Team/Settings/Insights, server-rendered (CSP-compliant).

## Decisions requiring human approval
| # | Decision | Recommendation |
|---|---|---|
| D-1 | Create `btree_gist` extension in production (DB-level overlap guarantee) | Approve after verifying on the production host; fallback = advisory lock (weaker) |
| D-2 | Separate `booking_services`/`booking_staff` tables vs reuse catalogue | Separate (approved in design; confirm) |
| D-3 | Consent capture: "Remind me" button in booking confirmation records UTILITY opt-in | Approve; legal/owner sign-off on wording |
| D-4 | Staff see all calendars or only their own | All in v1 (small businesses); per-staff later |
| D-5 | Staff WhatsApp alerts/daily schedule via UTILITY templates | Approve; dashboard remains primary |
| D-6 | Send booking reminders when conversation is staff-handled | Send (customer expects them) |
| D-7 | Immediate confirmation/cancel messages ignore the send window | Approve |
| D-8 | Production approval of migrations 0055–0057 (prerequisite for reminders) | Required before Phase 3 |
| D-9 | v1 scope: no payments/deposits, single location, one staff per booking, cancellation cutoff default 2 h | Approve |
| D-10 | Customer identity: phone-only contacts get `customers.identity_kind='phone_only'` (synthetic `wa_id`), never receive WhatsApp messages, and are promoted/merged on first inbound from the same number | Approve; adds 2 columns to `customers` in 0058 |
| D-11 | Staff daily schedule persisted in its own `booking_staff_digests` table (not a null-booking row in `booking_reminders`) | Approve (decided in design) |
| D-12 | Staff WhatsApp alerts and daily schedules go only to a **verified** staff number: the staff member sends `VERIFY <code>` from it; changing the number clears verification; unverified = dashboard only | Approved by owner 2026-12-09 (review fix) |

## Top risks
Meta template approval lag/re-categorisation; 0055–0057 not production-approved; pump throughput (one item/tenant/pass) and web-process-bound pumps; fixed quiet hours vs early appointments; `btree_gist` availability; staff WhatsApp 24 h window; DST bugs; regression risk to product tenants (mitigated by default `products` model and feature flags). Full register: Architecture doc §7.

## Recommended next steps
Phase 0 (decisions + `btree_gist` check + submit staging templates) → **Phase 1: migration 0058 + `saas/bookings.py` + concurrency tests** → Phase 2 dashboard ‖ Phase 3 reminders → Phase 4 AI (read-only first) → Phase 5 growth. Details: Roadmap.

---

## Engineering handover (final review)
**Verification performed:** all nine deliverables exist in `docs/booking/` (plus README index). The design was cross-checked against the repository by three parallel code audits (database/RLS/migrations; messaging/automation/outbound; bot/Studio/dashboard/tests) and spot-checked directly (e.g. `tenant_users` lacks an `(id, tenant_id)` key, `messaging_automations` CHECKs and delay bounds, fixed quiet hours, no existing `btree_gist`, next migration 0058). Existing vs proposed is labelled in each document. Internal consistency checked on names (`booking_reminders` kinds ↔ automation kinds ↔ templates), statuses, and decision numbers D-1…D-11.

**Build first:** Phase 1 only — migration 0058, `saas/bookings.py`, test-inventory registration, concurrency + isolation tests, behind `bookings.enabled` (off). It changes nothing for current tenants.
**Reuse:** tenancy/RLS patterns, `dispatch_reply`, template/consent services, `ConversationStateManager`, quotation-flow pattern, audit/validation helpers, dashboard shell.
**New development:** schema, availability/booking core, dashboard module, booking flow, reminder module, booking tests.
**Unresolved questions:** Does the production Postgres allow `btree_gist`? How long do Meta approvals take for the booking templates and will they stay UTILITY? Wording/legal basis of the consent button; whether staff must see only their own calendars; whether any tenant needs multi-location/multi-staff bookings in v1; `0057`'s `first_delay_minutes` CHECK vs booking kinds (resolve at implementation).
**Not done in this task:** no code, migration, prototype, or production/WhatsApp interaction; DB-backed tests could not be run in the sandbox (dependencies/Postgres absent).
