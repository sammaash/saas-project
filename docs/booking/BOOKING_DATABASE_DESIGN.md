# Booking System — Database Design (*Proposed*)

Conventions copied from migrations 0033/0055–0057: `uuid` PKs via `gen_random_uuid()`, `tenant_id uuid not null references public.tenants(id) on delete cascade`, `unique (id, tenant_id)` on every parent, **composite FKs** `(x_id, tenant_id)`, `text`+CHECK instead of enums, `jsonb_typeof = 'object'` checks, RLS enabled **and forced**, policy `<table>_backend_all` for `app_backend`, all Supabase default grants revoked, grants to `app_backend` only, **no DELETE grants**, and (fixing an inconsistency noted in 0056/0057) an `app.set_updated_at()` trigger on every table with `updated_at`.

## 1. Entity relationships

```mermaid
erDiagram
  tenants ||--o{ booking_services : has
  tenants ||--o{ booking_staff : has
  tenants ||--|| tenant_settings : "configuration.bookings"
  booking_services ||--o{ booking_service_staff : offered_by
  booking_staff ||--o{ booking_service_staff : performs
  booking_staff ||--o{ booking_working_hours : works
  booking_staff ||--o{ booking_time_off : unavailable
  customers ||--o{ bookings : books
  booking_services ||--o{ bookings : for
  booking_staff ||--o{ bookings : with
  bookings ||--o{ booking_events : audited
  bookings ||--o{ booking_reminders : schedules
  conversations ||--o{ bookings : originated
  products ||--o{ booking_services : "optional link (hybrid)"
  tenant_users ||--o| booking_staff : "optional login"
  messages ||--o{ booking_reminders : "outbound row"
```

## 2. Tables

### 2.1 `booking_services`
| Column | Type | Notes |
|---|---|---|
| id | uuid pk | |
| tenant_id | uuid not null | FK tenants |
| name | text not null | 1–120 chars; `name_normalized` generated lower(trim) |
| description | text | ≤ 1000 |
| category | text | free label for grouping |
| duration_minutes | int not null | check 5..720 |
| buffer_after_minutes | int not null default 0 | check 0..240 |
| price | numeric(12,2) | null = "price on request"; currency from tenant_settings |
| product_id | uuid | optional composite FK `(tenant_id, product_id) → products(tenant_id, id)` (hybrid tenants) |
| min_notice_minutes / max_advance_days | int | nullable overrides of tenant defaults |
| is_active | bool default true | archive = inactive (history kept) |
| sort_order | int default 0 | |
| attributes | jsonb object | industry extras (e.g. `{"requires_intake_form":true}`) — keeps one engine for all industries |
| created_at / updated_at | timestamptz | |
Constraints: `unique (id, tenant_id)`, `unique (tenant_id, name_normalized)`.

### 2.2 `booking_staff`
`id`, `tenant_id`, `display_name text not null`, `user_id uuid null` (optional link: composite FK `(tenant_id, user_id) → tenant_users(tenant_id, user_id)`; *tenant_users has `unique (tenant_id, user_id)` but no `(id, tenant_id)` key, so the link uses that pair*), `wa_number text null` (E.164, for staff alerts; PII), `receives_alerts bool default false`, `is_active bool`, `sort_order int`, `attributes jsonb`, timestamps. `unique (id, tenant_id)`; `unique (tenant_id, user_id) where user_id is not null`.

### 2.3 `booking_service_staff`
`tenant_id, service_id, staff_id` (PK all three), composite FKs to services and staff, optional `duration_minutes` / `price` per-staff overrides (null = inherit). Lets specialists have different durations/prices without new services.

### 2.4 `booking_working_hours` (weekly template)
`id, tenant_id, staff_id, weekday smallint (1=Mon..7=Sun), start_time time, end_time time, effective_from date null, effective_to date null`. Check `end_time > start_time`; several rows per weekday express split shifts/breaks. Times are **local wall-clock** in `tenant_settings.timezone`. Overlap of same staff/weekday/effective range prevented with an exclusion constraint on `(staff_id, weekday, timerange)` (btree_gist) or app validation if the extension is missing. A staff with no rows is **not bookable** (explicit opt-in to availability).

### 2.5 `booking_time_off`
`id, tenant_id, staff_id null` (null = tenant-wide closure/holiday), `start_at timestamptz, end_at timestamptz, kind text check in ('leave','break','closure','unavailable','other'), reason text, created_by`. Check `end_at > start_at`. Entered in local time in the UI, stored UTC. All-day/multi-day = start of first local day to start of day after last.

### 2.6 `bookings`
| Column | Type | Notes |
|---|---|---|
| id | uuid pk | |
| tenant_id | uuid | |
| reference | text | human code e.g. `BK-4F7Q2` (unique per tenant; random base32, no sequence table needed) |
| customer_id | uuid | composite FK customers |
| conversation_id | uuid null | composite FK conversations (set for WhatsApp-origin) |
| service_id, staff_id | uuid | composite FKs (staff required; "any specialist" is resolved before insert) |
| start_at, end_at | timestamptz | `end_at = start_at + duration` (snapshot) |
| blocked_during | tstzrange **generated** | `tstzrange(start_at, end_at + buffer_after, '[)')`; `buffer_after_minutes` snapshot column stored |
| status | text | `pending, confirmed, completed, cancelled, no_show` |
| source | text | `whatsapp_ai, dashboard, walk_in, phone, api` |
| is_walk_in | bool | |
| service_name, duration_minutes, price | snapshots | history unaffected by later service edits |
| notes | text | internal staff note (never sent to model/customer) |
| customer_note | text | from customer, ≤ 500 |
| idempotency_key | text | unique per tenant |
| version | int default 1 | optimistic lock |
| rescheduled_from_start_at | timestamptz | last previous start (full trail in events) |
| series_id | uuid null | **reserved** for recurring (future); no logic in v1 |
| cancelled_at, cancelled_by_type ('customer','staff','system'), cancel_reason | | |
| confirmed_at, completed_at, created_by | | |
Constraints: `unique (id, tenant_id)`; `unique (tenant_id, reference)`; `unique (tenant_id, idempotency_key)`; `check (end_at > start_at)`; status/source checks;
**`exclude using gist (tenant_id with =, staff_id with =, blocked_during with &&) where (status in ('pending','confirmed'))`** — the double-booking backstop.

Allowed transitions (enforced in service **and** by a small trigger for defence): `pending→confirmed|cancelled`, `confirmed→completed|no_show|cancelled`, terminal states immutable except `completed↔no_show` correction by owner.

### 2.7 `booking_events` (append-only audit; SELECT+INSERT only)
`id bigint identity, tenant_id, booking_id, event text` (`created, confirmed, rescheduled, cancelled, status_changed, note_changed, reminder_*`), `actor_type` (`customer, staff, owner, system, ai_flow`), `actor_user_id`, `detail jsonb object` (e.g. old/new start, staff). No message bodies or phone numbers. Index `(tenant_id, booking_id, id)` and `(tenant_id, id desc)`.

### 2.8 `booking_reminders` (automation work table — mirrors `quotation_followups`)
`id, tenant_id, booking_id, kind` (`confirmation, reminder_24h, reminder_2h, cancellation, reschedule, followup, rebook, staff_new_booking, staff_daily`), `anchor_start_at timestamptz` (booking start this row was computed for), `due_at`, `status` (`scheduled, sending, sent, skipped, stopped, failed, unknown`), `reason`, `attempted_at` (claim fence), `settled_at`, `message_id` (composite FK messages), `template_id`, `error_code`.
**Idempotency:** `unique (tenant_id, booking_id, kind, anchor_start_at)` — a reschedule changes `anchor_start_at`, so new reminder rows are created and the old ones are marked `stopped(superseded)`; a replayed schedule call is a no-op (`on conflict do nothing`). Partial due-index `(tenant_id, status, due_at) where status in ('scheduled','sending')`.
Staff daily schedule rows reference no booking (`booking_id null`, `staff_id`, `schedule_date`) with unique `(tenant_id, staff_id, schedule_date, kind)` — modelled as a second small table `booking_staff_digests` if the null-booking variant is judged too clumsy at implementation time.

### 2.9 Tenant configuration (no new table)
* `tenant_settings.configuration.business_model ∈ {products, services, hybrid}` (default absent ⇒ `products`, i.e. today's behaviour).
* `tenant_settings.configuration.bookings` object: `enabled`, `slot_granularity_minutes` (5–60, default 15), `min_notice_minutes` (default 60), `max_advance_days` (default 60), `cancellation_cutoff_hours` (default 2), `auto_confirm` (default true), `reminders` toggles + lead times, `send_window` (default 08:00–20:00), `staff_alerts`. Validated by a new `SectionSpec` in `bot_config.SECTIONS`, using the existing partial-update/`config_version` contract. Chosen over a table because it matches how `quotations.enabled` is handled and avoids another RLS table; operational data lives in tables.

### 2.10 Existing objects altered (migration 0059)
* `messaging_automations_kind_check` and `automation_events_kind_check`: widen to include `booking_reminder_24h`, `booking_reminder_2h`, `booking_confirmation`, `booking_followup`, `booking_rebook` (staff alerts are settings, not template automations). *Caution:* existing CHECKs `first_delay_minutes between 60 and 1200` / `second_delay_minutes between 1500 and 20160` assume quotation semantics; for booking kinds lead times live in `configuration.bookings`, so rows keep column defaults — verify during implementation, otherwise make the checks kind-conditional.
* `app.automation_due_tenants()`: `create or replace` adding `booking_reminders`; must keep SECURITY DEFINER, `search_path = pg_catalog, pg_temp`, owner `saas_platform_provisioner` (grant-create / alter owner / revoke dance), execute only to `app_backend`; plus provisioner SELECT policy/grant on the new table. `tests/test_migration_0038_pg17_nonsuperuser.py` pins definer ownership.
* `WHATSAPP_BUSINESS_TYPES` (Python tuple, not DB): add service types.

## 3. Indexes

| Index | Purpose |
|---|---|
| `bookings (tenant_id, staff_id, start_at)` where status in (pending, confirmed) | calendar + availability subtraction |
| GiST exclusion index (above) | overlap backstop (doubles as range index) |
| `bookings (tenant_id, start_at)` | tenant day/week list |
| `bookings (tenant_id, customer_id, start_at desc)` | customer history, "my bookings" |
| `bookings (tenant_id, status, start_at)` | status boards, follow-up scans |
| `booking_working_hours (tenant_id, staff_id, weekday)` | availability |
| `booking_time_off (tenant_id, staff_id, start_at, end_at)` + partial for `staff_id is null` | availability |
| `booking_reminders` due index (above) | pump scan |
| `booking_services (tenant_id, is_active, sort_order)` | catalogue listing |

## 4. Tenant isolation and RLS

Per table, exactly as 0057: `enable` + `force row level security`; `create policy <t>_backend_all on public.<t> for all to app_backend using (tenant_id = app.current_tenant_id()) with check (tenant_id = app.current_tenant_id())`; `revoke all … from public, anon, authenticated, app_backend` (and `service_role` if present) then `grant select, insert, update` (append-only `booking_events`: `select, insert`; **no DELETE anywhere**). Composite FKs make cross-tenant references impossible even if a bug passed a foreign id. `app.current_tenant_id()` is fail-closed (NULL ⇒ zero rows). Cross-tenant reads happen only in the `automation_due_tenants()` definer function, which returns tenant ids only.
Registration: add all tables to `TENANT_SCOPED_TABLES` and `AUTHENTICATED_INACCESSIBLE_TABLES` in `tests/saas_test_support.py`; `booking_events` also to the append-only list. `db/s6_security_*` need **no** change (they pin only 0046/0048 objects).

## 5. Migration plan

| File | Contents | Reversibility |
|---|---|---|
| `0058_bookings_core.sql` | `create extension if not exists btree_gist` (verify), services, staff, service_staff, working_hours, time_off, bookings (+exclusion), booking_events, triggers, RLS, grants | Purely additive. Forward-only runner ⇒ rollback = leave tables unused behind feature flag; an *emergency, manually reviewed* drop script is documented in the rollout plan (never run automatically). |
| `0059_booking_automations.sql` | `booking_reminders`, CHECK widening, replace `automation_due_tenants()`, grants | CHECK widening is backward compatible; old code ignores new kinds. |
| `db/seeds/0003_booking_demo.sql` (dev only) | fake salon tenant data (fake names/numbers) | idempotent, not ledgered |
Each starts with the standard header ("Test environment only until approved"). They are built into the Supabase bundle by `db/build_migration_bundle.py` with no per-file edits. The numbering test and ledger-parity test must pass.

## 6. Data integrity rules summary

No overlapping non-terminal bookings per staff (DB-enforced); staff must be assigned to the service and have working hours covering the slot (service-enforced, re-checked under lock); `end_at` derived server-side only; cancelled/no-show free the slot (excluded from the constraint predicate); snapshots keep history stable; deleting is never possible — services/staff are archived.

## 7. Performance notes

Hot path = availability (3 range reads) and booking insert (one row lock + GiST check). Expect < 20 ms DB time at 100k bookings/tenant with the indexes above. Watch: week view across many staff (cap), analytics aggregates (run on demand, indexed by `(tenant_id, start_at)`; materialise only if needed), reminder scan (partial index keeps it tiny).
