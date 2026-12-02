-- ============================================================================
-- 0056 -- WhatsApp broadcasts to opted-in customers
-- ============================================================================
-- Test environment only. NOT approved for any production apply; that needs the normal
-- owner-authorised apply process.
--
--   broadcasts            one owner-confirmed send of ONE Meta-approved template from ONE of
--                         the tenant's channels to the customers who opted in to its
--                         category: draft -> scheduled | sending -> paused <-> sending ->
--                         completed | cancelled. At most one unfinished broadcast per channel.
--   broadcast_recipients  the audience frozen at confirmation (one row per customer, so a
--                         customer can never receive the same broadcast twice) and each
--                         recipient's send outcome. Delivery receipts (delivered / read /
--                         failed) stay on the outbound messages row the send created.
--   broadcast_events      append-only history: created, previewed, test sends, confirmed,
--                         paused, resumed, cancelled, completed, automatic pauses.
--   app.broadcast_due_tenants()  the one cross-tenant read the sender needs: ids of active
--                         tenants with a broadcast that is sending, or scheduled and due.
--
-- Security model (as 0045/0053/0054/0055): RLS enabled AND forced; app_backend policies keyed
-- on app.current_tenant_id(); no DELETE grants (a broadcast is cancelled, never deleted;
-- history is append-only); child rows reference parents by (id, tenant_id).
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Broadcasts
-- ---------------------------------------------------------------------------
create table public.broadcasts (
  id               uuid        not null default gen_random_uuid(),
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  channel_id       uuid        not null,
  template_id      uuid        not null,
  name             text        not null,
  category         text        not null,
  audience         jsonb       not null default '{}'::jsonb,
  variable_values  jsonb       not null default '{}'::jsonb,
  status           text        not null default 'draft',
  scheduled_at     timestamptz,
  recipient_count  integer     not null default 0,
  test_send_count  integer     not null default 0,
  paused_reason    text,
  created_by       uuid,
  confirmed_by     uuid,
  confirmed_at     timestamptz,
  started_at       timestamptz,
  completed_at     timestamptz,
  cancelled_at     timestamptz,
  last_send_at     timestamptz,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (id),
  constraint broadcasts_id_tenant_key unique (id, tenant_id),
  constraint broadcasts_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id),
  constraint broadcasts_template_fk
    foreign key (template_id, tenant_id) references public.whatsapp_templates (id, tenant_id),
  constraint broadcasts_name_check check (char_length(btrim(name)) between 1 and 120),
  constraint broadcasts_category_check check (category in ('UTILITY', 'MARKETING')),
  constraint broadcasts_status_check
    check (status in ('draft', 'scheduled', 'sending', 'paused', 'completed', 'cancelled')),
  constraint broadcasts_scheduled_check check (status <> 'scheduled' or scheduled_at is not null),
  constraint broadcasts_confirmed_check
    check (status in ('draft', 'cancelled') or (confirmed_by is not null and confirmed_at is not null)),
  constraint broadcasts_counts_check check (recipient_count >= 0 and test_send_count >= 0),
  constraint broadcasts_audience_check check (jsonb_typeof(audience) = 'object'),
  constraint broadcasts_values_check check (jsonb_typeof(variable_values) = 'object'),
  constraint broadcasts_paused_reason_check
    check (paused_reason is null or char_length(paused_reason) <= 500)
);
-- One unfinished broadcast per channel at a time.
create unique index broadcasts_one_unfinished_per_channel
  on public.broadcasts (tenant_id, channel_id)
  where status in ('scheduled', 'sending', 'paused');
create index broadcasts_tenant_created_idx on public.broadcasts (tenant_id, created_at desc);
create index broadcasts_due_idx on public.broadcasts (status, scheduled_at)
  where status in ('scheduled', 'sending');

-- ---------------------------------------------------------------------------
-- 2. Recipients
-- ---------------------------------------------------------------------------
create table public.broadcast_recipients (
  id               uuid        not null default gen_random_uuid(),
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  broadcast_id     uuid        not null,
  customer_id      uuid        not null,
  status           text        not null default 'queued',
  skip_reason      text,
  message_id       uuid,
  provider_message_id text,
  error_code       text,
  error_message    text,
  attempted_at     timestamptz,
  sent_at          timestamptz,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (id),
  constraint broadcast_recipients_once unique (broadcast_id, customer_id),
  constraint broadcast_recipients_broadcast_fk
    foreign key (broadcast_id, tenant_id) references public.broadcasts (id, tenant_id)
    on delete cascade,
  constraint broadcast_recipients_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade,
  constraint broadcast_recipients_status_check
    check (status in ('queued', 'sending', 'sent', 'skipped', 'failed', 'unknown')),
  -- 'sending' is the claim: it always carries the attempt time, so a stuck claim is visible.
  constraint broadcast_recipients_sending_check
    check (status not in ('sending', 'sent', 'failed', 'unknown') or attempted_at is not null),
  constraint broadcast_recipients_sent_check
    check (status <> 'sent' or (provider_message_id is not null and sent_at is not null)),
  constraint broadcast_recipients_skip_check
    check ((status = 'skipped') = (skip_reason is not null)),
  constraint broadcast_recipients_text_check
    check ((skip_reason is null or char_length(skip_reason) <= 200)
           and (error_code is null or char_length(error_code) <= 100)
           and (error_message is null or char_length(error_message) <= 500))
);
create index broadcast_recipients_queue_idx
  on public.broadcast_recipients (broadcast_id, status, created_at);
create index broadcast_recipients_tenant_sent_idx
  on public.broadcast_recipients (tenant_id, attempted_at)
  where attempted_at is not null;

-- ---------------------------------------------------------------------------
-- 3. History
-- ---------------------------------------------------------------------------
create table public.broadcast_events (
  id            bigint      generated always as identity,
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  broadcast_id  uuid        not null,
  event         text        not null,
  actor_user_id uuid,
  detail        jsonb       not null default '{}'::jsonb,
  created_at    timestamptz not null default now(),
  primary key (id),
  constraint broadcast_events_broadcast_fk
    foreign key (broadcast_id, tenant_id) references public.broadcasts (id, tenant_id)
    on delete cascade,
  constraint broadcast_events_event_check check (char_length(event) between 1 and 60),
  constraint broadcast_events_detail_check check (jsonb_typeof(detail) = 'object')
);
create index broadcast_events_broadcast_idx on public.broadcast_events (broadcast_id, id);

-- ---------------------------------------------------------------------------
-- 4. RLS + grants
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['broadcasts', 'broadcast_recipients', 'broadcast_events']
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
grant select, insert, update on public.broadcasts to app_backend;
grant select, insert, update on public.broadcast_recipients to app_backend;
grant select, insert on public.broadcast_events to app_backend;
-- Supabase default privileges grant new sequences to its exposed roles (see 0041).
revoke all on sequence public.broadcast_events_id_seq from public, anon, authenticated;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on sequence public.broadcast_events_id_seq from service_role;
  end if;
end
$$;
grant usage, select on sequence public.broadcast_events_id_seq to app_backend;

-- ---------------------------------------------------------------------------
-- 5. Due tenants (the sender's one cross-tenant read: tenant ids only)
-- ---------------------------------------------------------------------------
-- The function owner (saas_platform_provisioner, NOLOGIN NOINHERIT NOBYPASSRLS) reads the
-- broadcasts table through a SELECT-only policy, as 0053 does for its definer functions.
create policy broadcasts_provisioner_select on public.broadcasts
  for select to saas_platform_provisioner using (true);
grant select on public.broadcasts to saas_platform_provisioner;

create or replace function app.broadcast_due_tenants()
returns setof uuid
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select distinct b.tenant_id
    from public.broadcasts b
    join public.tenants t on t.id = b.tenant_id and t.status = 'active'
   where b.status = 'sending'
      or (b.status = 'scheduled' and b.scheduled_at <= now())
   order by b.tenant_id
$$;
comment on function app.broadcast_due_tenants() is
  'Active tenants with a broadcast that is sending, or scheduled and due. Tenant ids only.';
revoke all on function app.broadcast_due_tenants() from public;
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.broadcast_due_tenants() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke execute on function app.broadcast_due_tenants() from anon, authenticated;
grant execute on function app.broadcast_due_tenants() to app_backend;
