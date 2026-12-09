-- ============================================================================
-- 0058 -- Bookings, Phase 1: core schema (services, staff, hours, time off, bookings, events)
-- ============================================================================
-- Test environment only. NOT approved for any production apply; that needs the normal
-- owner-authorised apply process.
--
-- Implements docs/booking/BOOKING_DATABASE_DESIGN.md sections 2.1-2.8b (Phase 1 scope):
--
--   btree_gist               trusted extension (PostgreSQL 13+), so the non-superuser migration
--                            role can create it (decision D-1).
--   customers                two additive columns for phone-only identities (decision D-10):
--                            identity_kind (default 'whatsapp', so every existing row and every
--                            existing code path is unchanged) and wa_verified_at.
--   booking_services         what a tenant sells by appointment.
--   booking_staff            who performs it (optional login link, verified alert number, D-12).
--   booking_service_staff    which staff perform which service, with optional overrides.
--   booking_working_hours    weekly local wall-clock template; overlap forbidden by exclusion.
--   booking_time_off         leave, breaks and tenant-wide closures (UTC instants).
--   bookings                 the appointment; the double-booking backstop is the GiST exclusion
--                            constraint bookings_no_overlap on (tenant, staff, blocked range).
--   booking_events           append-only audit (select + insert only).
--
-- NOT in this migration (Phase 3, migration 0059): booking_reminders, booking_staff_digests,
-- the messaging_automations / automation_events CHECK widening and the
-- app.automation_due_tenants() replacement. Nothing existing is altered except the two new
-- customers columns and their index.
--
-- Security model (as 0056/0057): RLS enabled AND forced; app_backend policies keyed on
-- app.current_tenant_id(); no DELETE grant anywhere; child rows reference parents by
-- (id, tenant_id) so a cross-tenant reference is impossible even if code passed a foreign id.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Extension (needed for uuid / smallint equality inside GiST exclusion constraints)
-- ---------------------------------------------------------------------------
create extension if not exists btree_gist;

-- ---------------------------------------------------------------------------
-- 2. Customer identity for phone-only contacts (D-10). Additive; defaults preserve behaviour.
-- ---------------------------------------------------------------------------
alter table public.customers
  add column if not exists identity_kind text not null default 'whatsapp',
  add column if not exists wa_verified_at timestamptz;

alter table public.customers
  add constraint customers_identity_kind_check
    check (identity_kind in ('whatsapp', 'phone_only')),
  -- The prefixes make a collision with a real WhatsApp id impossible (real ids are digits).
  add constraint customers_phone_only_wa_id_check
    check (identity_kind = 'whatsapp' or wa_id like 'phone:%' or wa_id like 'walkin:%');

comment on column public.customers.identity_kind is
  'whatsapp = verified WhatsApp identity (default). phone_only = staff-entered number or walk-in; never messaged until the customer writes first.';
comment on column public.customers.wa_verified_at is
  'Set when an inbound WhatsApp message from this wa_id was first processed.';

create unique index if not exists customers_tenant_phone_only_unique
  on public.customers (tenant_id, phone_normalized)
  where identity_kind = 'phone_only' and phone_normalized is not null;

-- ---------------------------------------------------------------------------
-- 3. Services
-- ---------------------------------------------------------------------------
create table public.booking_services (
  id                   uuid        not null default gen_random_uuid(),
  tenant_id            uuid        not null references public.tenants (id) on delete cascade,
  name                 text        not null,
  name_normalized      text        generated always as (lower(btrim(name))) stored,
  description          text,
  category             text,
  duration_minutes     integer     not null,
  buffer_after_minutes integer     not null default 0,
  price                numeric(12,2),
  product_id           uuid,
  min_notice_minutes   integer,
  max_advance_days     integer,
  is_active            boolean     not null default true,
  sort_order           integer     not null default 0,
  attributes           jsonb       not null default '{}'::jsonb,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  primary key (id),
  constraint booking_services_id_tenant_key unique (id, tenant_id),
  constraint booking_services_name_key unique (tenant_id, name_normalized),
  constraint booking_services_product_fk
    foreign key (tenant_id, product_id) references public.products (tenant_id, id),
  constraint booking_services_name_check check (char_length(btrim(name)) between 1 and 120),
  constraint booking_services_description_check
    check (description is null or char_length(description) <= 1000),
  constraint booking_services_category_check
    check (category is null or char_length(category) <= 80),
  constraint booking_services_duration_check check (duration_minutes between 5 and 720),
  constraint booking_services_buffer_check check (buffer_after_minutes between 0 and 240),
  constraint booking_services_price_check check (price is null or price >= 0),
  constraint booking_services_notice_check
    check (min_notice_minutes is null or min_notice_minutes between 0 and 43200),
  constraint booking_services_advance_check
    check (max_advance_days is null or max_advance_days between 1 and 730),
  constraint booking_services_attributes_check check (jsonb_typeof(attributes) = 'object')
);
create index booking_services_list_idx
  on public.booking_services (tenant_id, is_active, sort_order);

-- ---------------------------------------------------------------------------
-- 4. Staff
-- ---------------------------------------------------------------------------
create table public.booking_staff (
  id                   uuid        not null default gen_random_uuid(),
  tenant_id            uuid        not null references public.tenants (id) on delete cascade,
  display_name         text        not null,
  user_id              uuid,
  wa_number            text,
  wa_verified_number   text,
  wa_verified_at       timestamptz,
  wa_verify_code_hash  text,
  wa_verify_expires_at timestamptz,
  wa_verify_attempts   smallint    not null default 0,
  receives_alerts      boolean     not null default false,
  alert_scope          text        not null default 'assigned_only',
  is_active            boolean     not null default true,
  sort_order           integer     not null default 0,
  attributes           jsonb       not null default '{}'::jsonb,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  primary key (id),
  constraint booking_staff_id_tenant_key unique (id, tenant_id),
  constraint booking_staff_user_fk
    foreign key (tenant_id, user_id) references public.tenant_users (tenant_id, user_id),
  constraint booking_staff_name_check check (char_length(btrim(display_name)) between 1 and 120),
  constraint booking_staff_wa_number_check
    check (wa_number is null or wa_number ~ '^\+[1-9][0-9]{6,14}$'),
  -- A verified number is always the CURRENT number; the trigger below clears it on any change.
  constraint booking_staff_verified_check
    check ((wa_verified_number is null) = (wa_verified_at is null)
           -- IS NOT DISTINCT FROM, not '=': with wa_number NULL, '=' yields NULL and a CHECK
           -- passes on NULL, which would let a verified number exist without a current number.
           and (wa_verified_number is null or wa_verified_number is not distinct from wa_number)),
  -- D-12: only a verified number may receive staff alerts or digests.
  constraint booking_staff_alerts_verified_check
    check (not receives_alerts
           or (wa_number is not null and wa_verified_number is not null
               and wa_verified_number = wa_number and wa_verified_at is not null)),
  constraint booking_staff_verify_attempts_check check (wa_verify_attempts between 0 and 5),
  constraint booking_staff_alert_scope_check
    check (alert_scope in ('assigned_only', 'all_bookings')),
  constraint booking_staff_attributes_check check (jsonb_typeof(attributes) = 'object')
);
create unique index booking_staff_user_unique
  on public.booking_staff (tenant_id, user_id) where user_id is not null;
create index booking_staff_list_idx
  on public.booking_staff (tenant_id, is_active, sort_order);

-- Changing the number clears verification and any pending code in the same statement, so a
-- typo fix or a new phone always needs a new verification (design 2.2, rule 3). Alerts are
-- switched off at the same time (D-12): an unverified number never receives them.
create or replace function app.booking_staff_number_guard()
returns trigger
language plpgsql
as $$
begin
  if new.wa_number is distinct from old.wa_number then
    new.wa_verified_number := null;
    new.wa_verified_at := null;
    new.wa_verify_code_hash := null;
    new.wa_verify_expires_at := null;
    new.wa_verify_attempts := 0;
    new.receives_alerts := false;
  end if;
  return new;
end;
$$;
create trigger booking_staff_number_guard
  before update on public.booking_staff
  for each row execute function app.booking_staff_number_guard();

-- ---------------------------------------------------------------------------
-- 5. Service <-> staff assignment, with optional per-staff overrides
-- ---------------------------------------------------------------------------
create table public.booking_service_staff (
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  service_id       uuid        not null,
  staff_id         uuid        not null,
  duration_minutes integer,
  price            numeric(12,2),
  created_at       timestamptz not null default now(),
  primary key (tenant_id, service_id, staff_id),
  constraint booking_service_staff_service_fk
    foreign key (service_id, tenant_id) references public.booking_services (id, tenant_id),
  constraint booking_service_staff_staff_fk
    foreign key (staff_id, tenant_id) references public.booking_staff (id, tenant_id),
  constraint booking_service_staff_duration_check
    check (duration_minutes is null or duration_minutes between 5 and 720),
  constraint booking_service_staff_price_check check (price is null or price >= 0)
);
create index booking_service_staff_staff_idx
  on public.booking_service_staff (tenant_id, staff_id);

-- ---------------------------------------------------------------------------
-- 6. Weekly working hours (local wall-clock times in tenant_settings.timezone)
-- ---------------------------------------------------------------------------
do $$
begin
  if not exists (select 1 from pg_catalog.pg_type t
                  where t.typname = 'timerange' and t.typnamespace = 'app'::regnamespace) then
    create type app.timerange as range (subtype = time);
  end if;
end
$$;

create table public.booking_working_hours (
  id               uuid        not null default gen_random_uuid(),
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  staff_id         uuid        not null,
  weekday          smallint    not null,
  start_time       time        not null,
  end_time         time        not null,
  effective_from   date,
  effective_to     date,
  hours_during     app.timerange generated always as (app.timerange(start_time, end_time, '[)')) stored,
  effective_during daterange   generated always as (
                     daterange(coalesce(effective_from, '-infinity'::date),
                               coalesce(effective_to, 'infinity'::date), '[]')) stored,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (id),
  constraint booking_working_hours_id_tenant_key unique (id, tenant_id),
  constraint booking_working_hours_staff_fk
    foreign key (staff_id, tenant_id) references public.booking_staff (id, tenant_id),
  constraint booking_working_hours_weekday_check check (weekday between 1 and 7),
  constraint booking_working_hours_time_check check (end_time > start_time),
  constraint booking_working_hours_period_check
    check (effective_to is null or effective_from is null or effective_to >= effective_from),
  -- Same staff, same weekday: intervals may not overlap while their effective periods overlap.
  -- Half-open ranges: 09:00-12:00 and 12:00-17:00 touch and are allowed.
  constraint booking_working_hours_no_overlap
    exclude using gist (tenant_id with =, staff_id with =, weekday with =,
                        hours_during with &&, effective_during with &&)
);
create index booking_working_hours_staff_idx
  on public.booking_working_hours (tenant_id, staff_id, weekday);

-- ---------------------------------------------------------------------------
-- 7. Time off (staff-specific, or tenant-wide when staff_id is null)
-- ---------------------------------------------------------------------------
create table public.booking_time_off (
  id         uuid        not null default gen_random_uuid(),
  tenant_id  uuid        not null references public.tenants (id) on delete cascade,
  staff_id   uuid,
  start_at   timestamptz not null,
  end_at     timestamptz not null,
  kind       text        not null default 'unavailable',
  reason     text,
  created_by uuid,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (id),
  constraint booking_time_off_id_tenant_key unique (id, tenant_id),
  constraint booking_time_off_staff_fk
    foreign key (staff_id, tenant_id) references public.booking_staff (id, tenant_id),
  constraint booking_time_off_range_check check (end_at > start_at),
  constraint booking_time_off_kind_check
    check (kind in ('leave', 'break', 'closure', 'unavailable', 'other')),
  constraint booking_time_off_reason_check check (reason is null or char_length(reason) <= 300)
);
create index booking_time_off_staff_idx
  on public.booking_time_off (tenant_id, staff_id, start_at, end_at);
create index booking_time_off_tenant_wide_idx
  on public.booking_time_off (tenant_id, start_at, end_at) where staff_id is null;

-- ---------------------------------------------------------------------------
-- 8. Bookings
-- ---------------------------------------------------------------------------
create table public.bookings (
  id                         uuid        not null default gen_random_uuid(),
  tenant_id                  uuid        not null references public.tenants (id) on delete cascade,
  reference                  text        not null,
  customer_id                uuid        not null,
  conversation_id            uuid,
  service_id                 uuid        not null,
  staff_id                   uuid        not null,
  start_at                   timestamptz not null,
  end_at                     timestamptz not null,
  buffer_after_minutes       integer     not null default 0,
  blocked_until              timestamptz not null,
  -- tstzrange(timestamptz, timestamptz, text) is IMMUTABLE. The "+ buffer" addition is
  -- timestamptz + interval, which is only STABLE, so it lives in the trigger below.
  blocked_during             tstzrange   generated always as (tstzrange(start_at, blocked_until, '[)')) stored,
  status                     text        not null default 'pending',
  source                     text        not null,
  is_walk_in                 boolean     not null default false,
  service_name               text        not null,
  duration_minutes           integer     not null,
  price                      numeric(12,2),
  notes                      text,
  customer_note              text,
  idempotency_key            text        not null,
  version                    integer     not null default 1,
  rescheduled_from_start_at  timestamptz,
  series_id                  uuid,
  cancelled_at               timestamptz,
  cancelled_by_type          text,
  cancel_reason              text,
  confirmed_at               timestamptz,
  completed_at               timestamptz,
  created_by                 uuid,
  created_at                 timestamptz not null default now(),
  updated_at                 timestamptz not null default now(),
  primary key (id),
  constraint bookings_id_tenant_key unique (id, tenant_id),
  constraint bookings_reference_key unique (tenant_id, reference),
  constraint bookings_idempotency_key unique (tenant_id, idempotency_key),
  constraint bookings_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id),
  constraint bookings_conversation_fk
    foreign key (conversation_id, tenant_id) references public.conversations (id, tenant_id),
  constraint bookings_service_fk
    foreign key (service_id, tenant_id) references public.booking_services (id, tenant_id),
  constraint bookings_staff_fk
    foreign key (staff_id, tenant_id) references public.booking_staff (id, tenant_id),
  constraint bookings_reference_check check (reference ~ '^BK-[A-Z2-7]{5,12}$'),
  constraint bookings_range_check check (end_at > start_at),
  constraint bookings_buffer_check check (buffer_after_minutes between 0 and 240),
  constraint bookings_blocked_check check (blocked_until >= end_at),
  constraint bookings_status_check
    check (status in ('pending', 'confirmed', 'completed', 'cancelled', 'no_show')),
  constraint bookings_source_check
    check (source in ('whatsapp_ai', 'dashboard', 'walk_in', 'phone', 'api')),
  constraint bookings_duration_check check (duration_minutes between 5 and 720),
  constraint bookings_price_check check (price is null or price >= 0),
  constraint bookings_service_name_check check (char_length(service_name) between 1 and 120),
  constraint bookings_notes_check check (notes is null or char_length(notes) <= 2000),
  constraint bookings_customer_note_check
    check (customer_note is null or char_length(customer_note) <= 500),
  -- NOT NULL plus a length check: a plain UNIQUE would allow repeated NULLs.
  constraint bookings_idempotency_key_check
    check (char_length(btrim(idempotency_key)) between 8 and 200),
  constraint bookings_version_check check (version >= 1),
  constraint bookings_cancel_check
    check ((status = 'cancelled') = (cancelled_at is not null)
           and (cancelled_by_type is null or cancelled_by_type in ('customer', 'staff', 'system'))
           and (cancel_reason is null or char_length(cancel_reason) <= 300)),
  -- THE double-booking backstop: no two pending/confirmed bookings of one staff member may
  -- overlap, buffer included. Cancelled / no_show / completed rows free the slot.
  constraint bookings_no_overlap
    exclude using gist (tenant_id with =, staff_id with =, blocked_during with &&)
    where (status in ('pending', 'confirmed'))
);
create index bookings_staff_start_idx
  on public.bookings (tenant_id, staff_id, start_at) where status in ('pending', 'confirmed');
create index bookings_tenant_start_idx on public.bookings (tenant_id, start_at);
create index bookings_customer_idx on public.bookings (tenant_id, customer_id, start_at desc);
create index bookings_status_idx on public.bookings (tenant_id, status, start_at);

-- end_at and blocked_until are DERIVED, never supplied by a caller (a value passed in is
-- overwritten): end_at = start_at + duration, blocked_until = end_at + buffer_after.
create or replace function app.bookings_derive_range()
returns trigger
language plpgsql
as $$
begin
  new.end_at := new.start_at + make_interval(mins => new.duration_minutes);
  new.blocked_until := new.end_at + make_interval(mins => new.buffer_after_minutes);
  return new;
end;
$$;
create trigger bookings_derive_range
  before insert or update on public.bookings
  for each row execute function app.bookings_derive_range();

-- Allowed status transitions (the service enforces the same table; this is the defence).
--   pending   -> confirmed | cancelled
--   confirmed -> completed | no_show | cancelled
--   completed <-> no_show (owner correction); cancelled is final.
create or replace function app.bookings_status_guard()
returns trigger
language plpgsql
as $$
begin
  if new.status is distinct from old.status and not (
       (old.status = 'pending'   and new.status in ('confirmed', 'cancelled'))
    or (old.status = 'confirmed' and new.status in ('completed', 'no_show', 'cancelled'))
    or (old.status = 'completed' and new.status = 'no_show')
    or (old.status = 'no_show'   and new.status = 'completed')) then
    raise exception 'invalid booking status transition % -> %', old.status, new.status
      using errcode = 'check_violation', constraint = 'bookings_status_transition';
  end if;
  return new;
end;
$$;
create trigger bookings_status_guard
  before update of status on public.bookings
  for each row execute function app.bookings_status_guard();

-- ---------------------------------------------------------------------------
-- 9. Booking events (append-only audit; no message bodies, no phone numbers)
-- ---------------------------------------------------------------------------
create table public.booking_events (
  id            bigint      generated always as identity,
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  booking_id    uuid        not null,
  event         text        not null,
  actor_type    text        not null,
  actor_user_id uuid,
  detail        jsonb       not null default '{}'::jsonb,
  created_at    timestamptz not null default now(),
  primary key (id),
  constraint booking_events_booking_fk
    foreign key (booking_id, tenant_id) references public.bookings (id, tenant_id),
  constraint booking_events_event_check
    check (event in ('created', 'confirmed', 'rescheduled', 'cancelled', 'status_changed',
                     'note_changed', 'customer_identity_merged', 'reminder_scheduled',
                     'reminder_sent', 'reminder_skipped', 'reminder_failed', 'reminder_stopped')),
  constraint booking_events_actor_check
    check (actor_type in ('customer', 'staff', 'owner', 'system', 'ai_flow')),
  constraint booking_events_detail_check check (jsonb_typeof(detail) = 'object')
);
create index booking_events_booking_idx on public.booking_events (tenant_id, booking_id, id);
create index booking_events_tenant_idx on public.booking_events (tenant_id, id desc);

-- ---------------------------------------------------------------------------
-- 10. updated_at triggers
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['booking_services', 'booking_staff', 'booking_working_hours',
                           'booking_time_off', 'bookings']
  loop
    execute format('create trigger %I before update on public.%I '
                   'for each row execute function app.set_updated_at()', t || '_set_updated_at', t);
  end loop;
end
$$;

-- ---------------------------------------------------------------------------
-- 11. RLS + grants (backend only; no DELETE anywhere)
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['booking_services', 'booking_staff', 'booking_service_staff',
                           'booking_working_hours', 'booking_time_off', 'bookings',
                           'booking_events']
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('alter table public.%I force row level security', t);
    execute format('create policy %I on public.%I for all to app_backend '
                   'using (tenant_id = app.current_tenant_id()) '
                   'with check (tenant_id = app.current_tenant_id())', t || '_backend_all', t);
    execute format('revoke all on public.%I from public, anon, authenticated, app_backend', t);
    if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
      execute format('revoke all on public.%I from service_role', t);
    end if;
  end loop;
end
$$;
grant select, insert, update on public.booking_services to app_backend;
grant select, insert, update on public.booking_staff to app_backend;
grant select, insert, update on public.booking_service_staff to app_backend;
grant select, insert, update on public.booking_working_hours to app_backend;
grant select, insert, update on public.booking_time_off to app_backend;
grant select, insert, update on public.bookings to app_backend;
grant select, insert on public.booking_events to app_backend;
revoke all on sequence public.booking_events_id_seq from public, anon, authenticated;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on sequence public.booking_events_id_seq from service_role;
  end if;
end
$$;
grant usage, select on sequence public.booking_events_id_seq to app_backend;
