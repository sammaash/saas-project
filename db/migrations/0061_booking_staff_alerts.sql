-- ============================================================================
-- 0061 -- Bookings, Phase 3b: staff alerts and the staff daily schedule
-- ============================================================================
-- Implements docs/booking/BOOKING_AUTOMATION_DESIGN.md (Phase 3b: staff_new_booking,
-- staff_daily) and BOOKING_DATABASE_DESIGN.md sections 2.2 (verified staff numbers), 2.8 and 2.8a:
--
--   booking_reminders        staff_new_booking rows (one per recipient, recipient_type = 'staff');
--                            provider_message_id records the wamid of a staff send (staff
--                            messages have no customer conversation, so no messages row)
--   booking_staff_digests    the daily schedule: one row per (staff member, tenant-local date),
--                            created when a booking is made for that day, due 07:30 local
--   automation_events        kind CHECK widened with booking_staff_new_booking, booking_staff_daily
--                            (staff kinds are settings, NOT messaging_automations kinds)
--   app.automation_due_tenants()  also returns tenants with a due daily schedule.
--
-- Security model as 0060: RLS enabled AND forced; app_backend select/insert/update only (no
-- DELETE); children reference parents by (id, tenant_id); the provisioner may read only the three
-- columns the definer function needs (column grant, never the staff number).
-- Applied in production with the 0057 wrapper (temporary provisioner membership): the operator
-- cannot replace a provisioner-owned function otherwise.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. booking_reminders: staff alert rows
-- ---------------------------------------------------------------------------
alter table public.booking_reminders
  add column provider_message_id text,
  add constraint booking_reminders_provider_message_check
    check (provider_message_id is null or char_length(provider_message_id) between 1 and 200);
alter table public.booking_reminders
  drop constraint booking_reminders_kind_check,
  add constraint booking_reminders_kind_check
    check (kind in ('confirmation', 'reminder_24h', 'reminder_2h', 'cancellation', 'reschedule',
                    'staff_new_booking'));
-- Customer kinds are customer rows; the staff kind is a staff row with the number it goes to.
-- (The daily schedule is NOT a booking_reminders kind: it has its own table, decision D-11.)
alter table public.booking_reminders
  drop constraint booking_reminders_kind_recipient_check,
  add constraint booking_reminders_kind_recipient_check
    check ((kind = 'staff_new_booking') = (recipient_type = 'staff')
           and (recipient_type = 'customer' or wa_number_snapshot is not null));

-- ---------------------------------------------------------------------------
-- 2. booking_staff_digests: the staff daily schedule
-- ---------------------------------------------------------------------------
create table public.booking_staff_digests (
  id                  uuid        not null default gen_random_uuid(),
  tenant_id           uuid        not null references public.tenants (id) on delete cascade,
  staff_id            uuid        not null,
  schedule_date       date        not null,
  wa_number_snapshot  text        not null,
  due_at              timestamptz not null,
  status              text        not null default 'scheduled',
  reason              text,
  attempted_at        timestamptz,
  settled_at          timestamptz,
  template_id         uuid,
  provider_message_id text,
  booking_count       integer,
  error_code          text,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  primary key (id),
  constraint booking_staff_digests_id_tenant_key unique (id, tenant_id),
  constraint booking_staff_digests_day_key unique (tenant_id, staff_id, schedule_date),
  constraint booking_staff_digests_staff_fk
    foreign key (staff_id, tenant_id) references public.booking_staff (id, tenant_id),
  constraint booking_staff_digests_template_fk
    foreign key (template_id, tenant_id) references public.whatsapp_templates (id, tenant_id),
  constraint booking_staff_digests_status_check
    check (status in ('scheduled', 'sending', 'sent', 'skipped', 'stopped', 'failed', 'unknown')),
  constraint booking_staff_digests_sending_check
    check (status <> 'sending' or attempted_at is not null),
  constraint booking_staff_digests_reason_check
    check ((status in ('skipped', 'stopped')) <= (reason is not null)
           and (reason is null or char_length(reason) <= 60)),
  constraint booking_staff_digests_text_check
    check (char_length(wa_number_snapshot) between 1 and 64
           and (error_code is null or char_length(error_code) <= 60)
           and (provider_message_id is null or char_length(provider_message_id) between 1 and 200)
           and (booking_count is null or booking_count >= 0))
);
create index booking_staff_digests_due_idx
  on public.booking_staff_digests (tenant_id, status, due_at)
  where status in ('scheduled', 'sending');

alter table public.booking_staff_digests enable row level security;
alter table public.booking_staff_digests force row level security;
create policy booking_staff_digests_backend_all on public.booking_staff_digests
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
revoke all on public.booking_staff_digests from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    revoke all on public.booking_staff_digests from service_role;
  end if;
end
$$;
grant select, insert, update on public.booking_staff_digests to app_backend;

-- ---------------------------------------------------------------------------
-- 3. automation_events: the two staff kinds (audit only; not owner automations)
-- ---------------------------------------------------------------------------
alter table public.automation_events
  drop constraint automation_events_kind_check,
  add constraint automation_events_kind_check
    check (kind in ('quotation_followup', 'restock',
                    'booking_confirmation', 'booking_reminder_24h', 'booking_reminder_2h',
                    'booking_cancellation', 'booking_reschedule',
                    'booking_staff_new_booking', 'booking_staff_daily'));

-- ---------------------------------------------------------------------------
-- 4. Due tenants (tenant ids only)
-- ---------------------------------------------------------------------------
create policy booking_staff_digests_provisioner_select on public.booking_staff_digests
  for select to saas_platform_provisioner using (true);
-- Column grant: only what the definer function reads (never the staff number).
grant select (tenant_id, status, due_at) on public.booking_staff_digests to saas_platform_provisioner;

create or replace function app.automation_due_tenants()
returns setof uuid
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select distinct d.tenant_id
    from (
      select f.tenant_id from public.quotation_followups f
       where (f.status = 'scheduled' and f.due_at <= now()) or f.status = 'sending'
      union
      select s.tenant_id from public.restock_subscriptions s
       where (s.status = 'subscribed' and s.next_check_at <= now()) or s.status = 'sending'
      union
      select r.tenant_id from public.booking_reminders r
       where (r.status = 'scheduled' and r.due_at <= now()) or r.status = 'sending'
      union
      select g.tenant_id from public.booking_staff_digests g
       where (g.status = 'scheduled' and g.due_at <= now()) or g.status = 'sending'
    ) d
    join public.tenants t on t.id = d.tenant_id and t.status = 'active'
   order by d.tenant_id
$$;
comment on function app.automation_due_tenants() is
  'Active tenants with a due quotation follow-up, a restock subscription to check, a due '
  'booking message or a due staff daily schedule. Tenant ids only.';
revoke all on function app.automation_due_tenants() from public;
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0057)
alter function app.automation_due_tenants() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke execute on function app.automation_due_tenants() from anon, authenticated;
grant execute on function app.automation_due_tenants() to app_backend;
