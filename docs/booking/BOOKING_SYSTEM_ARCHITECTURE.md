# Booking System — Architecture

*Existing* = verified in the repo at `f20eae63`. *Proposed* = new, not yet built.

## 1. Audit of the existing platform (what we found)

| Area | Existing state | Booking implication |
|---|---|---|
| Tenancy | One shared schema, `tenant_id` on every row, RLS **enabled and forced**, policy `<table>_backend_all` for role `app_backend` keyed on `app.current_tenant_id()` (`0011`, `0057`). App code uses `saas/tenant_context.py::tenant_transaction` (`set_config('app.tenant_id', …, true)`). | Booking tables copy the 0057 pattern exactly. |
| Migrations | Forward-only `db/migrations/NNNN_*.sql`, immutable once applied (checksum), contiguous numbering test, no down files. Production applied via pasted bundle as a non-superuser. Newest table inventory lives in `tests/saas_test_support.py` (`TENANT_SCOPED_TABLES`). | Next is 0058. New tables must be registered in the test inventory. Rollback = feature flag + forward-fix. |
| Catalogue | `products`/`product_variants` (price, availability, stock). No duration, resource or time concept. | Services do **not** fit variants → new `booking_services` (optionally linked to a product for hybrid tenants). |
| Users/roles | `tenant_users.role ∈ {owner, staff}`, status invited/active/disabled; owner-only vs member checks enforced **in Flask** (`authz.py`: `member_required`, `owner_required`). No seats, no per-staff resource. | New `booking_staff` entity optionally linked to a `tenant_users` login. No new login roles in v1. |
| Customers/conversations | `customers` (unique wa_id per tenant), `conversations`, `messages`, composite `(id, tenant_id)` keys. | `bookings` references customers/conversations with composite FKs. |
| Automations | **Not a generic engine.** Two hard-coded kinds (`quotation_followup`, `restock`) with own tables, `messaging_automations` (kind CHECK), `automation_events` audit, DB-clock scheduling, claim-fence (`attempted_at`), `app.automation_due_tenants()` SECURITY DEFINER function, daemon-thread pump in each gunicorn worker. Migrations 0055–0057 are marked *test environment only, not approved for production*. | Booking reminders = a third kind following the same pattern. **Dependency:** 0055–0057 must reach production first. |
| Outbound | Single boundary `outbound_dispatch.dispatch_reply(... guard=…)` (conversation row lock, ai_mode suppression, guard callback, outcome classification; unknown outcomes never resent). The S6 FIFO worker (0046–0052) is schema + dormant code, **not deployed**. `docs/OUTBOUND_DELIVERY.md` is stale. | Use `dispatch_reply` with a guard. Do not depend on the S6 worker. |
| WhatsApp templates/consent | Full Meta template lifecycle (draft→validate→owner-approve→submit→webhook status), named variables only, `send_blocker` requires UTILITY opt-in for utility templates. Starter `appointment_reminder` (UTILITY; `customer_name`, `appointment_date`, `appointment_time`) exists but nothing sends it. Consent asked only after an order/quotation. | Reuse. Add booking-time consent capture (decision D-3). |
| Quiet hours | Fixed 21:00–08:00 tenant-local (`broadcasts.py:54`), not configurable. | Would delay early-morning reminders → booking-specific policy (see Automation doc). |
| Timezone | `tenant_settings.timezone` (default `Africa/Nairobi`); all instants `timestamptz`. | Compute in tenant zone with `zoneinfo`, store UTC. |
| Bot | Text-based `TOOL_CALL:` protocol; live model may only call `get_catalogue`, `get_business_rules`, `request_staff_handover`, `get_order_status` (`tool_policy.py`). Side-effecting flows (quotations) are deterministic code that writes customer text; `output_safety` blocks unbacked claims. | Bookings follow the quotation pattern: read-only tools for the model, **writes only via a deterministic flow with a button confirmation**. |
| Bot Studio | Platform-admin-only; config lives in `tenant_settings` jsonb; `business_type` is a free label in `configuration` limited to six retail-ish values; nothing branches on it. | Add `configuration.business_model` (products/services/hybrid) that actually drives UI + bot. |
| Dashboard | Flask blueprint `tenant_dashboard_bp`, `/t/<tenant>/…`, server-rendered Jinja, one `app.css`, **strict CSP (no inline JS/CSS, no CDN)**, global CSRF, no calendar UI. `services/orders.py` is not wired to any route. | Server-rendered calendar grid; small static JS file only. |
| Testing | unittest/pytest; most tests need a loopback Postgres (`SAAS_TEST_DATABASE_URL`, db `saas_platform`). CI: Postgres 16 + PG17/18 role-emulation, skipped tests fail CI. | New DB tests follow `SaasDatabaseTestCase`. In this sandbox deps/Postgres are absent, so no DB tests could be run (see Test Strategy). |

### Reuse / extend / build

* **Reuse as-is:** tenant isolation helpers, `customers`/`conversations`/`messages`, `dispatch_reply`, template lifecycle, `customer_messaging_consents`, `audit` service, `validation` helpers, layout/CSS/nav macros, CSRF/CSP, `tenant_transaction`, handover (`request_staff_handover`).
* **Extend:** `messaging_automations` + `automation_events` kind CHECKs, `app.automation_due_tenants()`, `automations.VARIABLES/KINDS/REASON_LABELS`, `automation_pump.run_once`, template starters, `bot_config.SECTIONS` (a "Bookings" section), `tool_policy`/`output_safety`/`_system_prompt`, `_nav.html`/`_icons.html`, `WHATSAPP_BUSINESS_TYPES`.
* **Build new:** booking schema (0058/0059), `saas/bookings.py` (availability + transactional booking core), `platform_admin/services/bookings.py` (validation/audit wrapper), `platform_admin/services/booking_flow.py` (deterministic WhatsApp flow), `booking_reminders.py` (automation module), dashboard routes/templates/JS, tests.

## 2. Component view

```mermaid
flowchart LR
  subgraph Channels
    WA[WhatsApp customer]
    DASH[Tenant dashboard<br/>owner/staff]
  end
  subgraph Web["Flask app (gunicorn)"]
    WH[/webhooks/whatsapp/]
    FLOW[booking_flow.py<br/>deterministic flow]
    BOT[BotResponseEngine<br/>read-only booking tools]
    ROUTES[tenant_dashboard routes<br/>/t/&lt;tenant&gt;/bookings]
    SVC[services/bookings.py<br/>validate + audit]
    PUMP[automation_pump thread<br/>+ booking_reminders]
  end
  CORE[[saas/bookings.py<br/>availability + transactional core]]
  DB[(PostgreSQL<br/>RLS forced)]
  META[Meta Graph API]

  WA --> WH --> FLOW --> CORE
  WH --> BOT -->|check_availability / list_services| CORE
  DASH --> ROUTES --> SVC --> CORE
  PUMP --> CORE
  CORE --> DB
  FLOW -->|dispatch_reply| META
  PUMP -->|dispatch_reply + guard| META
  SVC -. audit .-> DB
```

**Single source of truth:** every actor (dashboard, WhatsApp flow, model tools, reminder pump) goes through `saas/bookings.py`. No other code reads or writes booking tables. This is what guarantees "the AI never invents availability".

## 3. Services and API

### 3.1 Core service (`saas/bookings.py`, *Proposed*)

All functions take `tenant_id` from server context and open `tenant_transaction`.

| Function | Behaviour |
|---|---|
| `list_services(tenant_id, only_active=True)` | Services with duration, price. |
| `list_staff_for_service(tenant_id, service_id)` | Active staff assigned. |
| `get_availability(tenant_id, service_id, date_from, date_to, staff_id=None) -> list[Slot]` | Pure read; see §4. Returns signed slot tokens. |
| `create_booking(tenant_id, customer_id, service_id, staff_id\|None, start_at, source, idempotency_key, actor, notes)` | One transaction: lock → re-check → insert → audit event → schedule reminders. Raises `SlotUnavailable`, `OutsideBookingWindow`, `ServiceInactive`, etc. |
| `cancel_booking(tenant_id, booking_id, actor, reason)` | Status → `cancelled`, enforces cancellation cutoff for customer actors, stops pending reminders. |
| `reschedule_booking(tenant_id, booking_id, new_start_at, new_staff_id, actor, expected_version)` | Atomic: re-validate new slot excluding the booking itself, update in place, bump `version`, supersede reminders. |
| `set_status(...)` | confirm / complete / no_show with allowed-transition table. |
| `list_bookings(tenant_id, range, staff_id, status, customer_id)` | Calendar/list/history reads. |

### 3.2 Dashboard endpoints (*Proposed*, `tenant_dashboard_bp`, all `/t/<uuid:tenant_id>/…`)

| Method & path | Role | Purpose |
|---|---|---|
| GET `/bookings` (`?view=day|week&date=&staff=`) | member | Calendar |
| GET `/bookings/list` | member | Filterable list |
| GET/POST `/bookings/new` | member | Manual booking / walk-in (`source=dashboard|walk_in`) |
| GET `/bookings/<id>` | member | Detail + history |
| POST `/bookings/<id>/status` `/cancel` `/reschedule` | member | Lifecycle (CSRF) |
| GET `/bookings/slots` | member | JSON slots for the form (read-only) |
| GET/POST `/bookings/services…` | owner | Service CRUD/archive |
| GET/POST `/bookings/team…` | owner | Staff, assignment, hours, time-off |
| POST `/bookings/time-off` | member (own) / owner (any) | Leave/unavailable |
| GET/POST `/bookings/settings` | owner | Granularity, notice, cutoff, auto-confirm, reminders |
| GET `/bookings/analytics` | owner | Counts, no-show rate, utilisation |

Route naming prefix `tenant_dashboard.bookings…` so nav active-state (`ep.startswith`) works.

## 4. Availability and calendar logic

Inputs: service (duration `D`, `buffer_after` `B`), eligible staff, date range, tenant settings (granularity `G`, `min_notice`, `max_advance_days`), tenant timezone `Z`.

1. For each eligible staff and each local date in range, take the **weekly working intervals** (`booking_working_hours`, local wall-clock times, several rows per weekday = breaks) valid on that date.
2. Convert interval endpoints to UTC using `Z` (so DST is handled by converting per date, never by adding 24 h). Skip non-existent local times; ambiguous times take the first occurrence.
3. Subtract **time-off** (`booking_time_off`: staff-specific leave/breaks and tenant-wide closures `staff_id is null`) and the **blocked ranges** of non-terminal bookings (`pending`, `confirmed`) — a booking blocks `[start_at, blocked_until)`, where `blocked_until = end_at + buffer_after_minutes` is stored on the booking by trigger (DATABASE_DESIGN §2.6).
4. Walk each remaining free interval in steps of `G` and emit a start `s` when `[s, s + D + B)` fits entirely inside the free interval.
5. Drop starts earlier than `now + min_notice` or later than `now + max_advance_days`.
6. "Any specialist": return the union of starts; allocation at booking time picks the eligible staff member with the fewest bookings that day (ties: lowest `sort_order`, then id) — deterministic, documented.
7. Each slot carries a short-lived **signed token** (HMAC over tenant, service, staff, start, expiry). The token is an *opaque handle for the UI/bot*, **never an authorisation**: `create_booking` re-validates everything.

Complexity: O(staff × days × intervals) in memory after three indexed range reads; no caching in v1. Typical week for 10 staff is well under 10 ms of Python plus three queries.

## 5. Concurrency and double-booking prevention (defence in depth)

1. **Serialisation:** `create_booking`/`reschedule_booking` take `select … from booking_staff where id=$1 and tenant_id=$2 for update` (row lock on the staff row) inside the transaction, with `lock_timeout` from `db_errors.apply_session_limits`. Concurrent requests for the same staff queue; different staff proceed in parallel. Lock-timeout maps to a retryable "busy".
2. **Re-validation inside the lock** using the same availability function restricted to the requested start.
3. **Database backstop:** an `EXCLUDE USING gist (tenant_id WITH =, staff_id WITH =, blocked_during WITH &&) WHERE (status IN ('pending','confirmed'))` constraint (needs `btree_gist`, a *trusted* extension in PG ≥ 13 — **verify on the production host**, decision D-1). A violation (SQLSTATE 23P01) is translated to `SlotUnavailable`.
4. **Idempotency:** unique `(tenant_id, idempotency_key)`; WhatsApp flow uses the inbound message id (same convention as quotations), dashboard uses a form nonce. A replay returns the existing booking.
5. **Optimistic versioning** (`bookings.version`) for edit/reschedule/status to catch two staff editing at once.
6. **Fallback if `btree_gist` is unavailable:** keep (1)–(2), add `pg_advisory_xact_lock(hashtextextended(tenant_id||staff_id,0))`; weaker (no DB-level backstop) → needs sign-off.

No temporary "holds" in v1: a slot shown to a customer can be taken before they confirm; the confirm step re-validates and the flow offers the next alternatives. Trade-off: slightly worse UX under contention vs. no hold-expiry machinery. Revisit if deposits are added.

## 6. Cross-cutting

* **Security:** RLS forced on every table; no `DELETE` grant (bookings are cancelled, not removed); grants only to `app_backend`; tenant id never taken from request body, model output or slot token; dashboard authorisation by `member_required`/`owner_required`; staff-only fields (internal notes) never sent to the model or customer.
* **Privacy:** customer PII stays in `customers`; `bookings` stores ids and a snapshot of service name/price/duration only. Booking events store no message bodies. Logs never include phone numbers (existing redaction rules apply).
* **Errors:** typed exceptions (`SlotUnavailable`, `OutsideBookingWindow`, `ServiceInactive`, `StaffUnavailable`, `InvalidTransition`, `StaleVersion`, `Busy`) mapped to `ServiceError(status)` in the web layer and to platform-owned customer wording in the flow.
* **Audit:** append-only `booking_events` written in the same transaction as each change; dashboard actions also call `audit.record(...)` as for catalogue/quotations.
* **Observability:** reuse the existing OpenTelemetry/log redaction (`observability.py`); metrics: slot-conflict rate, lock-timeouts, reminder outcomes.

## 7. Dependencies, risks, trade-offs, bottlenecks

| # | Item | Impact | Mitigation |
|---|---|---|---|
| R1 | Migrations 0055–0057 (templates, consent, automations) are **not production-approved** | Booking reminders can't ship before them | Make production approval of 0055–0057 a Phase-0 prerequisite; phases 1–2 (core + dashboard) don't depend on them |
| R2 | Meta template approval lead time (hours–days) and possible re-categorisation UTILITY→MARKETING | Reminders blocked/unconsented | Ship starter templates early; surface status via `flag_attention`; 24h-window free-form fallback |
| R3 | Automation pump handles **one item per tenant per pass** (15 s busy) | A 09:00 clinic with 40 reminders drains in ~10 min | Booking module sends a bounded batch per pass with per-channel pacing (reuse broadcast pacing) |
| R4 | Pump lives in web process, no lease | OK with `skip locked` + claim fence, but a worker restart mid-send leaves `sending` rows | Reuse `expire_stuck` pattern |
| R5 | Fixed quiet hours 21:00–08:00 | 2 h reminder for 08:30 appointment would be deferred past start | Booking-specific send window (Automation doc §5) |
| R6 | `btree_gist` availability on the production Postgres (Supabase vs Railway) | No DB-level overlap guarantee | Verify in Phase 0; advisory-lock fallback |
| R7 | No staff seat/identity model; staff WhatsApp numbers are outside any 24h window | Daily-schedule WhatsApp delivery needs a UTILITY template to staff | Template to staff + dashboard as primary; decision D-5 |
| R8 | `docs/OUTBOUND_DELIVERY.md` stale; S6 worker dormant | Misleading docs | Do not build on S6; update doc separately |
| R9 | CSP forbids inline JS/CSS | Rich calendar libs unusable | Server-rendered grid + one static `bookings.js` |
| R10 | Business-model switch touches nav, bot prompt, Studio | Regression risk to product tenants | Default `products` = unchanged behaviour; feature flag per tenant; regression suite |
| R11 | Time zones/DST | Wrong slots twice a year | Local wall-clock rules, UTC storage, DST test matrix |
| R12 | Calendar read cost at scale | Week view for large teams | Indexes in DB doc; range-bounded queries; cap staff per view |

Trade-offs taken: separate `booking_services` instead of overloading `product_variants` (cleaner semantics, small duplication of pricing fields); staff table instead of generic "resources" (YAGNI; rooms/equipment can be a later `kind`); `buffer_after` only (no double-counting of adjacent buffers); no slot holds; deterministic flow for writes rather than free-form model tool calls (safer, matches quotations, less flexible conversation).

## 8. Assumptions (not silently decided)

A1 One location per tenant in v1. A2 One staff member per booking (no multi-staff services). A3 Customers are identified by their verified WhatsApp identity (`customers.wa_id`, `identity_kind='whatsapp'`). Dashboard/phone-only bookings create a `customers` row with `identity_kind='phone_only'` and a synthetic `wa_id` (`phone:<E.164>`); such contacts **never** receive WhatsApp messages until they message the business and are promoted/merged (DATABASE §2.8b, decision D-10). A4 Currency from `tenant_settings.currency`; price is informational (no payments v1). A5 Granularity default 15 min. A6 Staff see all calendars in v1 (small-business assumption). A7 `btree_gist` can be created by the migration role. A8 The 2 gunicorn workers + pump threads remain the runtime model.
