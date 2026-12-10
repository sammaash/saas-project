# Booking System — Database Design (*Proposed*)

Conventions copied from migrations 0033/0055–0057: `uuid` PKs via `gen_random_uuid()`, `tenant_id uuid not null references public.tenants(id) on delete cascade`, `unique (id, tenant_id)` on every parent, **composite FKs** `(x_id, tenant_id)`, `text`+CHECK instead of enums, `jsonb_typeof = 'object'` checks, RLS enabled **and forced**, policy `<table>_backend_all` for `app_backend`, all Supabase default grants revoked, grants to `app_backend` only, **no DELETE grants** (exception, owner decision 2026-12-09, migration 0059: DELETE on `booking_service_staff` and `booking_time_off` only), and (fixing an inconsistency noted in 0056/0057) an `app.set_updated_at()` trigger on every table with `updated_at`.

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
  booking_staff ||--o{ booking_staff_digests : "daily schedule"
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
`id`, `tenant_id`, `display_name text not null`, `user_id uuid null` (optional link: composite FK `(tenant_id, user_id) → tenant_users(tenant_id, user_id)`; *tenant_users has `unique (tenant_id, user_id)` but no `(id, tenant_id)` key, so the link uses that pair*), `wa_number text null` (E.164, for staff alerts; PII; entered by the owner, **unverified**), `wa_verified_number text null` (the number that passed verification), `wa_verified_at timestamptz null`, `wa_verify_code_hash text null` (SHA-256 of a one-time code; the code itself is never stored), `wa_verify_expires_at timestamptz null`, `wa_verify_attempts smallint not null default 0`, `receives_alerts bool default false`, `alert_scope text default 'assigned_only'` (`assigned_only` | `all_bookings`), `is_active bool`, `sort_order int`, `attributes jsonb`, timestamps. `unique (id, tenant_id)`; `unique (tenant_id, user_id) where user_id is not null`.

**Staff number verification (decision D-12; review fix).** A staff WhatsApp number receives customer data (names, times, services), so it must be proven to belong to that staff member before any WhatsApp alert or daily schedule is sent to it:
1. The owner (or the staff member, if linked by `user_id`) presses **Verify number** on the Team page. The service generates a 6-digit one-time code (cryptographically random), stores only `wa_verify_code_hash`, sets `wa_verify_expires_at = now() + 30 minutes`, resets `wa_verify_attempts = 0`, and shows the code on screen to the signed-in user only. Nothing is sent to the number.
2. The staff member sends `VERIFY <code>` **from that WhatsApp number** to the business number. The inbound handler (before the bot or booking flow) accepts it only if the tenant matches, the code hash matches, it has not expired, `wa_verify_attempts < 5`, and the sender's normalised `wa_id` **equals** the normalised `wa_number`. On success, in one transaction: `wa_verified_number = wa_number`, `wa_verified_at = now()`, the code columns are cleared. Every failed attempt increments `wa_verify_attempts` (5 failures void the code). The reply is a fixed text ("Number verified for <business> booking alerts" / "Code not valid"); the inbound message opens the 24 h window, so this needs no template.
3. **Changing `wa_number` clears verification** (`wa_verified_number`/`wa_verified_at` set to null in the same update, enforced by a BEFORE UPDATE trigger as well as the service), so a typo fix or a new phone always needs a new verification. In the same transaction, every pending staff row for that staff member (`booking_reminders` with `recipient_type='staff'` and `booking_staff_digests`, status `scheduled`) is settled `stopped(number_changed)`; a row already `sending` is caught by the send-time rule below.
4. **Send rule (binding invariant):** the destination of a staff alert or digest is **always the row's `wa_number_snapshot`**, never a number re-read at send time. At send time, under the claim fence, the guard re-reads `booking_staff` and sends only if `receives_alerts` is true, `wa_verified_at is not null` and `row.wa_number_snapshot = booking_staff.wa_number = booking_staff.wa_verified_number`. If the number changed since the row was created the row is settled `skipped(number_changed)`; if the number is not (or no longer) verified, `skipped(number_not_verified)`. A queued row therefore never goes to an old number and never silently changes recipient, and the snapshot in the row is exactly where the message went. Unverified staff get the dashboard alert only.
5. Audit: requested, verified, failed (attempt count only), voided and cleared events are written to `public.audit_log` (`entity_type='booking_staff'`, `entity_id` = staff id, `metadata` without the number or code). They are not `booking_events`, which are per booking.
Optional re-verification: the owner can require re-verification after N days (`tenant_settings.configuration.bookings.staff_verify_max_age_days`, default off); expired verification behaves as unverified.

### 2.3 `booking_service_staff`
`tenant_id, service_id, staff_id` (PK all three), composite FKs to services and staff, optional `duration_minutes` / `price` per-staff overrides (null = inherit). Lets specialists have different durations/prices without new services.

### 2.4 `booking_working_hours` (weekly template)
`id, tenant_id, staff_id, weekday smallint (1=Mon..7=Sun), start_time time, end_time time, effective_from date null, effective_to date null`. Check `end_time > start_time`; check `effective_to is null or effective_from is null or effective_to >= effective_from`; several rows per weekday express split shifts/breaks. Times are **local wall-clock** in `tenant_settings.timezone`.

**Overlap rule (exact; review fix).** Migration 0058 creates `create type app.timerange as range (subtype = time)` and two generated stored columns: `hours_during app.timerange generated always as (app.timerange(start_time, end_time, '[)')) stored` and `effective_during daterange generated always as (daterange(coalesce(effective_from, '-infinity'::date), coalesce(effective_to, 'infinity'::date), '[]')) stored` (both expressions are IMMUTABLE). Then `exclude using gist (tenant_id with =, staff_id with =, weekday with =, hours_during with &&, effective_during with &&)` (requires `btree_gist`, which 0058 creates if missing; there is no app-only fallback). Meaning: two intervals of the same staff member on the same weekday may not overlap in time **while their effective periods overlap**; touching intervals (`09:00-12:00` and `12:00-17:00`) are allowed because the ranges are half-open.
**Future schedule changes:** a new weekly schedule starting on date D is saved by `bookings.replace_schedule(staff, D, rows)` in one transaction: current open-ended rows get `effective_to = D - 1`, new rows get `effective_from = D`. Their effective periods then do not overlap, so current and future schedules coexist. Availability for a local date uses only rows whose `effective_during` contains that date. Bookings already made after D are not moved; the Team page lists any that fall outside the new hours for the owner to handle. A staff with no rows is **not bookable** (explicit opt-in to availability).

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
| buffer_after_minutes | int not null default 0 | snapshot of the service's buffer at booking time; `check (buffer_after_minutes between 0 and 240)` |
| blocked_until | timestamptz not null | `end_at + make_interval(mins => buffer_after_minutes)`, set by the `bookings_set_blocked_until` BEFORE INSERT OR UPDATE OF `end_at, buffer_after_minutes` trigger (never by callers); `check (blocked_until >= end_at)` |
| blocked_during | tstzrange **generated stored** | `generated always as (tstzrange(start_at, blocked_until, '[)')) stored`. Why not `end_at + interval` inside the generated column: `timestamptz + interval` is only STABLE in PostgreSQL, and generated columns and exclusion-constraint expressions must be IMMUTABLE, so the addition lives in the trigger and the generated column only calls the immutable `tstzrange(timestamptz, timestamptz, text)` |
| status | text | `pending, confirmed, completed, cancelled, no_show` |
| source | text | `whatsapp_ai, dashboard, walk_in, phone, api` |
| is_walk_in | bool | |
| service_name, duration_minutes, price | snapshots | history unaffected by later service edits |
| notes | text | internal staff note (never sent to model/customer) |
| customer_note | text | from customer, ≤ 500 |
| idempotency_key | text not null | unique per tenant; `check (length(btrim(idempotency_key)) between 8 and 200)`. Every creation path must supply one: WhatsApp = inbound message id; dashboard/walk-in/phone = a per-render form token (hidden field, generated server-side, so a double-submit is one booking); API = caller-supplied header. The service rejects a missing key before the INSERT, and NOT NULL is the database backstop, since a plain `unique` would allow repeated NULLs |
| version | int default 1 | optimistic lock |
| rescheduled_from_start_at | timestamptz | last previous start (full trail in events) |
| series_id | uuid null | **reserved** for recurring (future); no logic in v1 |
| cancelled_at, cancelled_by_type ('customer','staff','system'), cancel_reason | | |
| confirmed_at, completed_at, created_by | | |
Constraints: `unique (id, tenant_id)`; `unique (tenant_id, reference)`; `unique (tenant_id, idempotency_key)` (key is NOT NULL); `check (end_at > start_at)`; `check (blocked_until >= end_at)`; status/source checks;
**`exclude using gist (tenant_id with =, staff_id with =, blocked_during with &&) where (status in ('pending','confirmed'))`** — the double-booking backstop.

Allowed transitions (enforced in service **and** by a small trigger for defence): `pending→confirmed|cancelled`, `confirmed→completed|no_show|cancelled`, terminal states immutable except `completed↔no_show` correction by owner.

### 2.7 `booking_events` (append-only audit; SELECT+INSERT only)
`id bigint identity, tenant_id, booking_id, event text` with a CHECK listing exactly: `created, confirmed, rescheduled, cancelled, status_changed, note_changed, customer_identity_merged, reminder_scheduled, reminder_sent, reminder_skipped, reminder_failed, reminder_stopped` (`customer_identity_merged` is written by the phone-only promotion in §2.8b; adding a new event value requires a migration that widens the CHECK), `actor_type` (`customer, staff, owner, system, ai_flow`), `actor_user_id`, `detail jsonb object` (e.g. old/new start, staff). No message bodies or phone numbers. Index `(tenant_id, booking_id, id)` and `(tenant_id, id desc)`.

### 2.8 `booking_reminders` (automation work table — mirrors `quotation_followups`)
`id, tenant_id, booking_id, kind` (`confirmation, reminder_24h, reminder_2h, cancellation, reschedule, followup, rebook, staff_new_booking`), `recipient_type` (`customer` | `staff`), `staff_id` (nullable; composite FK `booking_staff`, set only for staff-addressed rows), `wa_number_snapshot` (E.164 number the row was addressed to, captured at row creation for audit; for customer rows the customer's number), `anchor_start_at timestamptz` (booking start this row was computed for), `due_at`, `status` (`scheduled, sending, sent, skipped, stopped, failed, unknown`), `reason`, `attempted_at` (claim fence), `settled_at`, `message_id` (composite FK messages), `template_id`, `error_code`.
**Recipient model (review fix):** customer-facing kinds have `recipient_type='customer'` and `staff_id IS NULL`. `staff_new_booking` has `recipient_type='staff'` and a non-null `staff_id`; **one row per recipient staff member**. Recipients are resolved at booking-creation time as: the assigned `bookings.staff_id` (if `receives_alerts`) plus any other active staff flagged `receives_alerts` and `alert_scope='all_bookings'` (default `assigned_only`). CHECK: `(kind = 'staff_new_booking') = (recipient_type = 'staff')` and `(recipient_type = 'staff') = (staff_id is not null)`. The snapshot number plus the row's `message_id`/`status` give an unambiguous audit of who was notified.
**Idempotency:** unique index `ux_booking_reminders_recipient` on `(tenant_id, booking_id, kind, anchor_start_at, coalesce(staff_id, '00000000-0000-0000-0000-000000000000'::uuid))` — one customer row per kind/anchor and one staff row per recipient; a reschedule changes `anchor_start_at`, so new reminder rows are created and the old ones are marked `stopped(superseded)`; a replayed schedule call is a no-op (`on conflict do nothing`). Partial due-index `(tenant_id, status, due_at) where status in ('scheduled','sending')`.
`booking_reminders` is **customer- and booking-facing only**: `booking_id` is `NOT NULL` and `staff_daily` is **not** a kind in it and must not appear in its CHECK, in `BOOKING_KIND_MAP` for this table, or in the migration (decision D-11, closes the earlier "null booking_id or second table" ambiguity). Staff-facing per-booking alerts (`staff_new_booking`) stay in this table because they do reference a booking; they are recipient-addressed as above. `staff_daily` exists only as the `booking_staff_digests` work kind and as `automation_events.kind = booking_staff_daily`; the canonical-kind test asserts it is rejected by the `booking_reminders` CHECK. The staff daily schedule lives in its own table, §2.8a.

### 2.8a `booking_staff_digests` (staff daily schedule work table)
| Column | Type | Notes |
|---|---|---|
| id | uuid pk | |
| tenant_id | uuid not null | FK tenants, `on delete cascade` |
| staff_id | uuid not null | composite FK `(staff_id, tenant_id) → booking_staff(id, tenant_id)` |
| schedule_date | date not null | the staff member's **tenant-local** calendar date being summarised |
| due_at | timestamptz not null | local 07:30 (configurable) on `schedule_date`, converted to UTC, then clamped into the send window |
| status | text not null | `scheduled, sending, sent, skipped, stopped, failed, unknown` (same vocabulary and meaning as `booking_reminders`) |
| wa_number_snapshot | text not null | the verified staff number at row creation; the only destination this row can be sent to (§2.2 send rule) |
| reason | text | e.g. `no_bookings`, `no_wa_number`, `number_not_verified`, `number_changed`, `alerts_off`, `template_missing`, `send_blocked` |
| booking_count | int | snapshot at claim time (the digest text is **rendered at send time** from live bookings, never stored; no names or phone numbers persisted) |
| attempted_at | timestamptz | claim fence (as in `booking_reminders`) |
| settled_at | timestamptz | |
| message_id | uuid null | composite FK `(message_id, tenant_id) → messages`; staff digests have no conversation, so the outbound row is recorded via the staff-notification path described in AUTOMATION §7; if that path cannot store a `messages` row, the column stays null and `automation_events` is the record |
| template_id | uuid null | approved template used |
| error_code | text | |
| created_at | timestamptz default now() | |
Constraints: `unique (tenant_id, staff_id, schedule_date)` (one digest per staff per day — the idempotency key; a replayed scheduler pass is `on conflict do nothing`); `unique (id, tenant_id)`; status check.
Indexes: partial due index `(tenant_id, status, due_at) where status in ('scheduled','sending')` (pump scan); `(tenant_id, staff_id, schedule_date desc)` (Team page delivery state).
RLS/grants: identical to `booking_reminders` (`enable` + `force`, `<t>_backend_all` policy on `tenant_id = app.current_tenant_id()`, provisioner SELECT policy for the due-tenants scan, no `authenticated` access). Added to `TENANT_SCOPED_TABLES` and `AUTHENTICATED_INACCESSIBLE_TABLES`.
**Row creation:** a tenant-local daily pass (run by the pump once per tenant per local day, idempotent) inserts one row per active staff member with `receives_alerts`, a **verified** `wa_number` (§2.2 send rule), and working hours on that date, with `wa_number_snapshot` = that verified number; at claim time the guard applies the §2.2 send rule (snapshot = current number = verified number) and settles `skipped(number_changed)` or `skipped(number_not_verified)` otherwise. **Due-scan semantics:** `status='scheduled' and due_at <= now()` is claimed (`attempted_at = now()`, status `sending`) exactly like reminders; at claim time the guard re-reads bookings for that staff/date; zero bookings ⇒ `skipped(no_bookings)`; unknown outcomes are never retried. `app.automation_due_tenants()` (0059) unions this table with `booking_reminders`.

### 2.8b Customer identity for phone-only contacts (decision D-10)
**Existing fact:** `public.customers.wa_id` is `NOT NULL`, opaque, unique per tenant, and is the *verified* WhatsApp identity (the inbound webhook `from`). It is never a place to put an unverified phone number. `phone_normalized` is optional and non-unique. The simulator already uses a synthetic `simulator-<uuid>` `wa_id` that is hidden from the portal — there is precedent for non-WhatsApp rows, but it is done by naming convention, which is too fragile to rely on for consent.

**Design (additive, in migration 0058):** add two columns to `public.customers`:
* `identity_kind text not null default 'whatsapp'` with `check (identity_kind in ('whatsapp','phone_only'))` — existing rows default to `whatsapp`, so current behaviour is unchanged;
* `wa_verified_at timestamptz null` — set when an inbound WhatsApp message from this `wa_id` is first processed (backfill is not required; the **only** gate is `identity_kind`).
Plus `unique (tenant_id, phone_normalized) where identity_kind = 'phone_only'` (partial index) so quick-create cannot make duplicate phone-only contacts.

**Phone-only row:** created by the dashboard quick-create (staff entered a phone number; walk-in with a name only may omit the phone). `wa_id = 'phone:' || <E.164 normalised number>` (or `'walkin:' || gen_random_uuid()` when no number), `identity_kind = 'phone_only'`, `phone_normalized` set when known, `metadata.source = 'dashboard'`. The `phone:`/`walkin:` prefixes make a collision with a real WhatsApp id impossible (real ids are digits only).

**Rules (enforced in `saas/bookings.py`, `automation` send guards and the customer service, and tested):**
1. **No outbound WhatsApp to a phone-only contact — ever.** Every send path (booking reminders, confirmations, follow-ups, rebook, broadcasts, quotation/restock automations via `send_blocker`) treats `identity_kind <> 'whatsapp'` as a hard block with reason `phone_only_contact`. Reminders for such bookings are `skipped(phone_only_contact)`, visible in the booking detail; staff are told "This customer has not messaged you on WhatsApp, so no reminders will be sent."
2. **No consent is inferred.** Consent rows (`customer_messaging_consents`) can only be created for `whatsapp` identities; verbal consent recorded by staff applies only after promotion (rule 3).
3. **Promotion/merge on first inbound.** When an inbound message arrives from a `wa_id` whose normalised number equals a phone-only contact's `phone_normalized` in the same tenant, `customers.promote_phone_contact()` runs in one tenant transaction under the existing customer upsert lock: (a) if **no** `whatsapp` row exists for that `wa_id`, the phone-only row is converted in place (`wa_id` set to the real id, `identity_kind='whatsapp'`, `wa_verified_at = now()`), preserving its `id` so all bookings keep pointing at it; (b) if a `whatsapp` row already exists (race or earlier chat), only current `bookings` rows are re-pointed to the WhatsApp row (`booking_events` are append-only and are **never** updated: historical events keep the phone-only id, and the read path resolves old ids through the merge event) and the phone-only row is deleted if it has no other references, else left `phone_only` and flagged for staff. Every promotion writes a `booking_events` row (`customer_identity_merged`, ids only). The merge is automatic **only** on exact normalised-number equality; name similarity never merges.
4. **Manual merge** of ambiguous duplicates (e.g. number typed with a typo) is a staff action on the customer page, audited, never automatic.
5. **WhatsApp bookings** always use the verified `customer_wa_id` from `ToolContext`; the AI can never create or look up phone-only contacts.
6. **Portal/analytics:** phone-only contacts are listed with a "no WhatsApp yet" badge; broadcast and automation audience queries add `identity_kind = 'whatsapp'`. The `hide_simulator` filter is unchanged.
7. **Number validation:** E.164 normalisation with a server-side library, rejecting numbers that fail validation; staff-entered numbers are *not* proof of WhatsApp reachability, which is exactly why rule 1 exists.
This keeps one `customers` table (no parallel contacts table), keeps `wa_id` semantics intact, and defers the only risky step (messaging) until the customer proves WhatsApp reachability themselves.

### 2.9 Tenant configuration (no new table)
* `tenant_settings.configuration.business_model ∈ {products, services, hybrid}` (default absent ⇒ `products`, i.e. today's behaviour).
* `tenant_settings.configuration.bookings` object: `enabled`, `slot_granularity_minutes` (5–60, default 15), `min_notice_minutes` (default 60), `max_advance_days` (default 60), `cancellation_cutoff_hours` (default 2), `auto_confirm` (default true), `reminders` toggles + lead times, `send_window` (default 08:00–20:00), `staff_alerts`. Validated by a new `SectionSpec` in `bot_config.SECTIONS`, using the existing partial-update/`config_version` contract. Chosen over a table because it matches how `quotations.enabled` is handled and avoids another RLS table; operational data lives in tables.

### 2.10 Existing objects altered (migration 0059)
* `messaging_automations_kind_check` and `automation_events_kind_check`: widen to include `booking_reminder_24h`, `booking_reminder_2h`, `booking_confirmation`, `booking_followup`, `booking_rebook` (staff alerts are settings, not template automations). *Caution:* existing CHECKs `first_delay_minutes between 60 and 1200` / `second_delay_minutes between 1500 and 20160` assume quotation semantics; for booking kinds lead times live in `configuration.bookings`, so rows keep column defaults — verify during implementation, otherwise make the checks kind-conditional.
* `app.automation_due_tenants()`: `create or replace` adding **both `booking_reminders` and `booking_staff_digests`** (union of tenants with due `scheduled`/`sending` rows in either table); must keep SECURITY DEFINER, `search_path = pg_catalog, pg_temp`, owner `saas_platform_provisioner` (grant-create / alter owner / revoke dance), execute only to `app_backend`; plus a provisioner SELECT policy/grant on **each** of the two new tables (`booking_reminders`, `booking_staff_digests`). `tests/test_migration_0038_pg17_nonsuperuser.py` pins definer ownership.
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
| `booking_staff_digests` due index and unique key (§2.8a) | pump scan, idempotency |
| `booking_services (tenant_id, is_active, sort_order)` | catalogue listing |

## 4. Tenant isolation and RLS

Per table, exactly as 0057: `enable` + `force row level security`; `create policy <t>_backend_all on public.<t> for all to app_backend using (tenant_id = app.current_tenant_id()) with check (tenant_id = app.current_tenant_id())`; `revoke all … from public, anon, authenticated, app_backend` (and `service_role` if present) then `grant select, insert, update` (append-only `booking_events`: `select, insert`; **no DELETE anywhere in 0058; migration 0059 then grants DELETE on `booking_service_staff` and `booking_time_off` only**). Composite FKs make cross-tenant references impossible even if a bug passed a foreign id. `app.current_tenant_id()` is fail-closed (NULL ⇒ zero rows). Cross-tenant reads happen only in the `automation_due_tenants()` definer function, which returns tenant ids only.
Registration: add all tables to `TENANT_SCOPED_TABLES` and `AUTHENTICATED_INACCESSIBLE_TABLES` in `tests/saas_test_support.py`; `booking_events` also to the append-only list. `db/s6_security_*` need **no** change (they pin only 0046/0048 objects).

## 5. Migration plan

| File | Contents | Reversibility |
|---|---|---|
| `0058_bookings_core.sql` | `create extension if not exists btree_gist` (verify), **`customers.identity_kind` / `wa_verified_at` columns + partial unique index (§2.8b; additive, defaults preserve behaviour)**, services, staff, service_staff, working_hours, time_off, bookings (+exclusion), booking_events, triggers, RLS, grants | Purely additive. Forward-only runner ⇒ rollback = leave tables unused behind feature flag; an *emergency, manually reviewed* drop script is documented in the rollout plan (never run automatically). |
| `0059_bookings_removals.sql` (built, T1014) | `grant delete` on `booking_service_staff` and `booking_time_off` to `app_backend`; nothing else | Additive; reversal is a forward migration that revokes. **The Phase 3 automations migration below therefore becomes `0060`.** |
| `0060_booking_automations.sql` (built, Phase 3a) | `booking_reminders` (with recipient columns; customer rows only, enforced by `booking_reminders_kind_recipient_check`), `messaging_automations` / `automation_events` kind CHECKs widened with the five customer kinds, `automation_due_tenants()` replaced (adds `booking_reminders`), provisioner SELECT policy/grant, app_backend select/insert/update (no DELETE) | CHECK widening is backward compatible; old code ignores new kinds. |
| `0061_booking_staff_alerts.sql` (built, Phase 3b) | `booking_staff_digests` (one row per staff per local date; provisioner column grant on `tenant_id, status, due_at` only), `staff_new_booking` added to the `booking_reminders` kind CHECK, recipient CHECK replaced (staff kind = staff row with a number), `booking_reminders.provider_message_id` (staff sends have no `messages` row), `automation_events` CHECK adds `booking_staff_new_booking` / `booking_staff_daily`, due-tenants function adds the digests | Additive. Production apply needs the 0057 wrapper (temporary provisioner membership): `tests/test_migration_0061_path.py` C05 reproduces the failure without it. |
| `db/seeds/0003_booking_demo.sql` (dev only) | fake salon tenant data (fake names/numbers) | idempotent, not ledgered |
Each starts with the standard header ("Test environment only until approved"). They are built into the Supabase bundle by `db/build_migration_bundle.py` with no per-file edits. The numbering test and ledger-parity test must pass.

## 6. Data integrity rules summary

No overlapping non-terminal bookings per staff (DB-enforced); staff must be assigned to the service and have working hours covering the slot (service-enforced, re-checked under lock); `end_at` derived server-side only; cancelled/no-show free the slot (excluded from the constraint predicate); snapshots keep history stable; deleting is never possible — services/staff are archived.

## 7. Performance notes

Hot path = availability (3 range reads) and booking insert (one row lock + GiST check). Expect < 20 ms DB time at 100k bookings/tenant with the indexes above. Watch: week view across many staff (cap), analytics aggregates (run on demand, indexed by `(tenant_id, start_at)`; materialise only if needed), reminder scan (partial index keeps it tiny).
