-- ============================================================================
-- 0060 -- Bookings, Phase 3a: customer booking messages (confirmation, notices, reminders)
-- ============================================================================
-- Implements docs/booking/BOOKING_AUTOMATION_DESIGN.md (Phase 3a scope: customer messages only)
-- and BOOKING_DATABASE_DESIGN.md section 2.8:
--
--   booking_reminders        the work table: one row per (booking, kind, booking start) for the
--                            customer, scheduled in the same transaction as the booking change and
--                            sent by the automation sender. Same claim / settle model as
--                            quotation_followups (0057): scheduled -> sending -> sent | failed |
--                            unknown, or skipped / stopped with a reason. Unknown outcomes are
--                            never resent.
--   messaging_automations    kind CHECK widened with the five owner-configurable booking kinds
--   automation_events        kind CHECK widened with the same five kinds
--   app.automation_due_tenants()  now also returns tenants with a due booking message.
--
-- Phase 3b (staff alerts, staff daily schedule) adds booking_staff_digests and the staff kinds in
-- its own migration. The recipient columns (recipient_type, staff_id) exist already so that 3b only
-- widens CHECKs; in this migration every row is a customer row (CHECK enforced).
--
-- Security model (as 0057/0058): RLS enabled AND forced; app_backend policy keyed on
-- app.current_tenant_id(); select/insert/update only (no DELETE); child rows reference parents by
-- (id, tenant_id); the provisioner reads due work only through the definer function.
-- Nothing existing is dropped; the two CHECKs are replaced by wider ones (every existing row still
-- satisfies them).
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Work table
-- ---------------------------------------------------------------------------
create table public.booking_reminders (
  id                 uuid        not null default gen_random_uuid(),
  tenant_id          uuid        not null references public.tenants (id) on delete cascade,
  booking_id         uuid        not null,
  kind               text        not null,
  recipient_type     text        not null default 'customer',
  staff_id           uuid,
  customer_id        uuid        not null,
  wa_number_snapshot text,
  anchor_start_at    timestamptz not null,
  due_at             timestamptz not null,
  status             text        not null default 'scheduled',
  reason             text,
  attempted_at       timestamptz,
  settled_at         timestamptz,
  message_id         uuid,
  template_id        uuid,
  error_code         text,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  primary key (id),
  constraint booking_reminders_id_tenant_key unique (id, tenant_id),
  constraint booking_reminders_booking_fk
    foreign key (booking_id, tenant_id) references public.bookings (id, tenant_id),
  constraint booking_reminders_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id),
  constraint booking_reminders_staff_fk
    foreign key (staff_id, tenant_id) references public.booking_staff (id, tenant_id),
  constraint booking_reminders_message_fk
    foreign key (message_id, tenant_id) references public.messages (id, tenant_id),
  constraint booking_reminders_template_fk
    foreign key (template_id, tenant_id) references public.whatsapp_templates (id, tenant_id),
  constraint booking_reminders_kind_check
    check (kind in ('confirmation', 'reminder_24h', 'reminder_2h', 'cancellation', 'reschedule')),
  constraint booking_reminders_recipient_check
    check (recipient_type in ('customer', 'staff')
           and (recipient_type = 'staff') = (staff_id is not null)),
  -- Phase 3a: every kind above is customer-facing. 3b replaces this when staff kinds arrive.
  constraint booking_reminders_kind_recipient_check check (recipient_type = 'customer'),
  constraint booking_reminders_status_check
    check (status in ('scheduled', 'sending', 'sent', 'skipped', 'stopped', 'failed', 'unknown')),
  constraint booking_reminders_sending_check
    check (status <> 'sending' or attempted_at is not null),
  constraint booking_reminders_reason_check
    check ((status in ('skipped', 'stopped')) <= (reason is not null)
           and (reason is null or char_length(reason) <= 60)),
  constraint booking_reminders_text_check
    check ((error_code is null or char_length(error_code) <= 60)
           and (wa_number_snapshot is null or char_length(wa_number_snapshot) between 1 and 64))
);
-- Idempotency: one customer row per (booking, kind, start); one staff row per recipient (3b).
create unique index ux_booking_reminders_recipient
  on public.booking_reminders
     (tenant_id, booking_id, kind, anchor_start_at,
      (coalesce(staff_id, '00000000-0000-0000-0000-000000000000'::uuid)));
create index booking_reminders_due_idx
  on public.booking_reminders (tenant_id, status, due_at)
  where status in ('scheduled', 'sending');
create index booking_reminders_booking_idx
  on public.booking_reminders (tenant_id, booking_id);

-- ---------------------------------------------------------------------------
-- 2. Kind CHECKs (wider; every existing row still passes)
-- ---------------------------------------------------------------------------
alter table public.messaging_automations
  drop constraint messaging_automations_kind_check,
  add constraint messaging_automations_kind_check
    check (kind in ('quotation_followup', 'restock',
                    'booking_confirmation', 'booking_reminder_24h', 'booking_reminder_2h',
                    'booking_cancellation', 'booking_reschedule'));
alter table public.automation_events
  drop constraint automation_events_kind_check,
  add constraint automation_events_kind_check
    check (kind in ('quotation_followup', 'restock',
                    'booking_confirmation', 'booking_reminder_24h', 'booking_reminder_2h',
                    'booking_cancellation', 'booking_reschedule'));

-- ---------------------------------------------------------------------------
-- 3. RLS + grants
-- ---------------------------------------------------------------------------
alter table public.booking_reminders enable row level security;
alter table public.booking_reminders force row level security;
create policy booking_reminders_backend_all on public.booking_reminders for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
revoke all on public.booking_reminders from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.booking_reminders from service_role;
  end if;
end
$$;
grant select, insert, update on public.booking_reminders to app_backend;

-- ---------------------------------------------------------------------------
-- 4. Due tenants (tenant ids only)
-- ---------------------------------------------------------------------------
create policy booking_reminders_provisioner_select on public.booking_reminders
  for select to saas_platform_provisioner using (true);
-- Column grant: the provisioner can read only what the definer function needs (no customer,
-- number, message or error columns), unlike the whole-table grants 0057 made for its tables.
grant select (tenant_id, status, due_at) on public.booking_reminders to saas_platform_provisioner;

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
    ) d
    join public.tenants t on t.id = d.tenant_id and t.status = 'active'
   order by d.tenant_id
$$;
comment on function app.automation_due_tenants() is
  'Active tenants with a due quotation follow-up, a restock subscription to check or a due '
  'booking message. Tenant ids only.';
revoke all on function app.automation_due_tenants() from public;
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0057)
alter function app.automation_due_tenants() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke execute on function app.automation_due_tenants() from anon, authenticated;
grant execute on function app.automation_due_tenants() to app_backend;
