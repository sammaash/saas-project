-- ============================================================================
-- 0076 -- Out-of-stock flow: asks log, team alert / evening summary ledger, settings (T1060)
-- ============================================================================
-- Not applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT: the out-of-stock flow detects the
-- missing tables and does nothing, and every earlier behaviour (the 0057 restock offer, the menu's
-- "out of stock" reply) stays exactly as it was.
--
-- Number: the next free one after 0073-0075, which T1053-T1055 claim.
--
-- Reuses 0057 (messaging_automations 'restock', restock_subscriptions, automation_events). Adds:
--
--   stockout_rollout   ONE platform row: when this flow was introduced. The business switch is ON by
--                      default only for tenants created at or after that moment; every earlier tenant
--                      stays OFF until its owner turns it on. (No backfill, no row is written for any
--                      existing tenant.) Holds no tenant data (RLS enabled, not forced).
--   stockout_settings  per-tenant evening-summary settings (on/off, time of day; default on, 18:00).
--   stockout_asks      one row per (product, customer, tenant-local day): "a customer asked for this
--                      while it was out of stock". It carries NO phone number and no message text; the
--                      counts in the alert and the summary come from here.
--   stockout_notices   the idempotency ledger of the staff messages: kind 'alert' (one per product per
--                      day) and kind 'summary' (one per tenant per day). A row is inserted BEFORE the
--                      message is sent, so a replay or a second worker can never send it twice.
--   app.stockout_due_tenants()   the summary sender's one cross-tenant read: tenant ids only.
--
-- Security model (as 0057): RLS enabled AND forced; app_backend policies keyed on
-- app.current_tenant_id(); no DELETE grants; child rows reference parents by (id, tenant_id) so a
-- cross-tenant row is impossible. Nothing existing is altered.
--
-- Additive and reversible (a NEW forward migration, never by editing this file):
--   drop function app.stockout_due_tenants();
--   drop table public.stockout_notices, public.stockout_asks, public.stockout_settings,
--              public.stockout_rollout;
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.messaging_automations') is null
     or pg_catalog.to_regclass('public.restock_subscriptions') is null then
    raise exception using errcode = '55000',
      message = '0076 pre-check: migration 0057 (messaging automations) must be applied first';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Rollout marker (platform-owned, no tenant data)
-- ---------------------------------------------------------------------------
create table if not exists public.stockout_rollout (
  singleton  boolean     not null default true primary key,
  applied_at timestamptz not null default now(),
  constraint stockout_rollout_singleton_check check (singleton)
);
/* Data written by this migration - expected rows: 1 (the single stockout_rollout row). */
insert into public.stockout_rollout (singleton) values (true) on conflict do nothing;
do $$
declare
  v_rows integer;
begin
  select count(*) into v_rows from public.stockout_rollout;
  if v_rows <> 1 then
    raise exception '0076 rollout: expected rows: 1, found %', v_rows;
  end if;
end
$$;
alter table public.stockout_rollout enable row level security;
-- Not forced: it holds no tenant data, and the owner must be able to read/seed it on any role model.
drop policy if exists stockout_rollout_backend_select on public.stockout_rollout;
create policy stockout_rollout_backend_select on public.stockout_rollout
  for select to app_backend using (true);
revoke all on public.stockout_rollout from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.stockout_rollout from service_role;
  end if;
end
$$;
grant select on public.stockout_rollout to app_backend;

-- ---------------------------------------------------------------------------
-- 2. Evening-summary settings
-- ---------------------------------------------------------------------------
create table if not exists public.stockout_settings (
  tenant_id       uuid        not null references public.tenants (id) on delete cascade,
  summary_enabled boolean     not null default true,
  summary_time    time        not null default time '18:00',
  updated_by      uuid,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  primary key (tenant_id)
);

-- ---------------------------------------------------------------------------
-- 3. Asks: one per product + customer + tenant-local day
-- ---------------------------------------------------------------------------
create table if not exists public.stockout_asks (
  id          uuid        not null default gen_random_uuid(),
  tenant_id   uuid        not null references public.tenants (id) on delete cascade,
  product_id  uuid        not null,
  customer_id uuid        not null,
  asked_on    date        not null,
  created_at  timestamptz not null default now(),
  primary key (id),
  constraint stockout_asks_once unique (tenant_id, product_id, customer_id, asked_on),
  constraint stockout_asks_product_fk
    foreign key (tenant_id, product_id) references public.products (tenant_id, id)
    on delete cascade,
  constraint stockout_asks_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade
);
create index if not exists stockout_asks_day_idx
  on public.stockout_asks (tenant_id, asked_on, product_id);
create index if not exists stockout_asks_recent_idx
  on public.stockout_asks (created_at);

-- ---------------------------------------------------------------------------
-- 4. Staff-message ledger (alert per product per day, summary per tenant per day)
-- ---------------------------------------------------------------------------
create table if not exists public.stockout_notices (
  id          uuid        not null default gen_random_uuid(),
  tenant_id   uuid        not null references public.tenants (id) on delete cascade,
  kind        text        not null,
  product_id  uuid,
  notice_date date        not null,
  status      text        not null default 'sending',
  attempts    smallint    not null default 1,
  reason      text,
  sent_at     timestamptz,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  primary key (id),
  constraint stockout_notices_product_fk
    foreign key (tenant_id, product_id) references public.products (tenant_id, id)
    on delete cascade,
  constraint stockout_notices_kind_check check (kind in ('alert', 'summary')),
  constraint stockout_notices_status_check
    check (status in ('sending', 'sent', 'failed', 'skipped')),
  constraint stockout_notices_shape_check
    check ((kind = 'alert') = (product_id is not null)),
  constraint stockout_notices_reason_check check (reason is null or char_length(reason) <= 120)
);
create unique index if not exists stockout_notices_alert_once
  on public.stockout_notices (tenant_id, product_id, notice_date) where kind = 'alert';
create unique index if not exists stockout_notices_summary_once
  on public.stockout_notices (tenant_id, notice_date) where kind = 'summary';

-- ---------------------------------------------------------------------------
-- 5. RLS + grants
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['stockout_settings', 'stockout_asks', 'stockout_notices']
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('alter table public.%I force row level security', t);
    execute format('drop policy if exists %I on public.%I', t || '_backend_all', t);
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
grant select, insert, update on public.stockout_settings to app_backend;
grant select, insert on public.stockout_asks to app_backend;
grant select, insert, update on public.stockout_notices to app_backend;

-- ---------------------------------------------------------------------------
-- 6. Due tenants (tenant ids only), same ownership pattern as app.automation_due_tenants()
-- ---------------------------------------------------------------------------
drop policy if exists stockout_asks_provisioner_select on public.stockout_asks;
create policy stockout_asks_provisioner_select on public.stockout_asks
  for select to saas_platform_provisioner using (true);
drop policy if exists stockout_notices_provisioner_select on public.stockout_notices;
create policy stockout_notices_provisioner_select on public.stockout_notices
  for select to saas_platform_provisioner using (true);
grant select on public.stockout_asks to saas_platform_provisioner;
grant select on public.stockout_notices to saas_platform_provisioner;

create or replace function app.stockout_due_tenants()
returns setof uuid
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select distinct a.tenant_id
    from public.stockout_asks a
    join public.tenants t on t.id = a.tenant_id and t.status = 'active'
   where a.created_at > now() - interval '30 hours'
     and not exists (select 1 from public.stockout_notices n
                      where n.tenant_id = a.tenant_id and n.kind = 'summary'
                        and n.notice_date = a.asked_on
                        and (n.status in ('sent', 'skipped') or n.attempts >= 3))
   order by a.tenant_id
$$;
comment on function app.stockout_due_tenants() is
  'Active tenants with an out-of-stock ask in the last 30 hours whose evening summary is not settled. Tenant ids only.';
revoke all on function app.stockout_due_tenants() from public;
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0057)
alter function app.stockout_due_tenants() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke execute on function app.stockout_due_tenants() from anon, authenticated;
grant execute on function app.stockout_due_tenants() to app_backend;
