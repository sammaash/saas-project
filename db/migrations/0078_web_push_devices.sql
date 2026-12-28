-- ============================================================================
-- 0078 -- Phone push notifications: device subscriptions and a delivery record (T1105)
-- ============================================================================
-- NOT applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package (docs/INBOX.md, "Owner steps to switch on"). The application runs with this
-- migration ABSENT: every page, the reply path and every pump work as before, the Settings card
-- says "not set up on the server yet", and the push loop finds nothing to do.
--
-- Two small tables and one narrow function:
--
--   push_devices      one row per (business, member, browser/phone). Holds the Web Push endpoint and
--                     its two keys (sensitive: never logged, never shown), the member's four
--                     choices for THIS device, and bookkeeping (created, last success, failure
--                     count, disabled). Endpoint is unique per (tenant, user). The application keeps
--                     at most 10 devices per member and replaces the oldest.
--   push_deliveries   one row per (device, event key): "this notice was claimed / sent / seen /
--                     skipped". The primary key is what makes one event go to one device at most
--                     once, however many gunicorn workers run. Rows older than two days are removed
--                     by a bounded clean-up in the application. No message text, no customer data,
--                     no endpoint: only the event key (for example 'order:<uuid>').
--   app.push_active_tenants()
--                     the sender's one cross-tenant read: ids of ACTIVE businesses that have at least
--                     one enabled device. Tenant ids only.
--   app.push_release_endpoint(user, endpoint, auth)
--                     the one cross-tenant write: when another member signs in on a browser (or turns
--                     notifications on there), every OTHER member's enabled row for that browser's
--                     endpoint (in any business) is switched off, so the earlier member's notices stop.
--                     The caller must present the subscription's auth secret, which only that browser
--                     holds; without it nothing changes. It only sets disabled / disabled_reason /
--                     updated_at and never adds or enables a device.
--
-- Additive: no existing table, policy, grant, constraint, index or row is changed and nothing is
-- written (no backfill). Both tables: RLS enabled AND forced, one policy keyed on
-- app.current_tenant_id(), nothing for anon/authenticated/service_role. app_backend gets
-- select/insert/update/delete (devices are removed by their member; old delivery rows by the
-- clean-up), never truncate. A device row goes with its member (FK to tenant_users) and its business.
--
-- ROLLBACK NOTE (a NEW forward migration, never by editing this file). While the objects are absent
-- (or after the application code that reads them is rolled back) nothing depends on them:
--     drop function app.push_release_endpoint(uuid, text, text);
--     drop function app.push_active_tenants();
--     drop table public.push_deliveries;
--     drop table public.push_devices;
-- No other object is affected; the application falls back to "not set up yet" by itself.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 0. Pre-checks (fail closed)
-- ---------------------------------------------------------------------------
do $$
begin
  if pg_catalog.to_regclass('public.tenants') is null
     or pg_catalog.to_regclass('public.tenant_users') is null then
    raise exception using errcode = '55000',
      message = '0078 pre-check: tenants and tenant_users must exist first';
  end if;
  if pg_catalog.to_regclass('public.push_devices') is not null
     or pg_catalog.to_regclass('public.push_deliveries') is not null then
    raise exception using errcode = '55000',
      message = '0078 pre-check: public.push_devices or public.push_deliveries already exists';
  end if;
  if pg_catalog.to_regprocedure('app.push_active_tenants()') is not null
     or pg_catalog.to_regprocedure('app.push_release_endpoint(uuid,text,text)') is not null then
    raise exception using errcode = '55000',
      message = '0078 pre-check: app.push_active_tenants() or app.push_release_endpoint() already exists';
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_platform_provisioner') then
    raise exception using errcode = '55000',
      message = '0078 pre-check: role saas_platform_provisioner is missing (migration 0016)';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Tables
-- ---------------------------------------------------------------------------
create table public.push_devices (
  id               uuid        not null default gen_random_uuid(),
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  user_id          uuid        not null,
  endpoint         text        not null,
  p256dh           text        not null,
  auth             text        not null,
  browser_id       uuid,
  choices          jsonb       not null
                   default '{"attention": true, "order": true, "hot_lead": true, "handover": false}'::jsonb,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  last_success_at  timestamptz,
  failure_count    integer     not null default 0,
  disabled         boolean     not null default false,
  disabled_reason  text,
  constraint push_devices_pkey primary key (id),
  constraint push_devices_id_tenant_key unique (id, tenant_id),
  constraint push_devices_endpoint_key unique (tenant_id, user_id, endpoint),
  constraint push_devices_member_fkey foreign key (tenant_id, user_id)
    references public.tenant_users (tenant_id, user_id) on delete cascade,
  constraint push_devices_endpoint_check
    check (endpoint like 'https://%' and length(endpoint) between 20 and 1000),
  constraint push_devices_keys_check
    check (length(p256dh) between 20 and 200 and length(auth) between 8 and 64),
  constraint push_devices_choices_check check (jsonb_typeof(choices) = 'object'),
  constraint push_devices_failures_check check (failure_count >= 0),
  constraint push_devices_reason_check check (disabled_reason is null or length(disabled_reason) <= 40)
);
create index push_devices_member_idx on public.push_devices (tenant_id, user_id, created_at);
create index push_devices_browser_idx on public.push_devices (tenant_id, user_id, browser_id);
create index push_devices_active_idx on public.push_devices (tenant_id) where not disabled;

comment on table public.push_devices is
  'Web Push subscriptions (0078): one per business member device. endpoint, p256dh and auth are '
  'sensitive: never logged, audited or shown. browser_id: the server-set cookie of the browser it was '
  'turned on in; signing out ends that cookie and removes the rows.';

create table public.push_deliveries (
  tenant_id        uuid        not null,
  device_id        uuid        not null,
  event_key        text        not null,
  status           text        not null,
  attempts         integer     not null default 0,
  next_attempt_at  timestamptz,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  constraint push_deliveries_pkey primary key (tenant_id, device_id, event_key),
  constraint push_deliveries_device_fkey foreign key (device_id, tenant_id)
    references public.push_devices (id, tenant_id) on delete cascade,
  constraint push_deliveries_key_check check (length(event_key) between 1 and 200),
  constraint push_deliveries_status_check
    check (status in ('claimed', 'sent', 'retry', 'seen', 'old', 'resolved', 'skipped', 'failed', 'lost')),
  constraint push_deliveries_attempts_check check (attempts between 0 and 10)
);
create index push_deliveries_open_idx on public.push_deliveries (tenant_id, status, next_attempt_at)
  where status in ('claimed', 'retry');
create index push_deliveries_age_idx on public.push_deliveries (tenant_id, created_at);

comment on table public.push_deliveries is
  'One row per (device, event key) (0078): the primary key makes a notice go to a device at most '
  'once. No message text, no customer data.';

-- ---------------------------------------------------------------------------
-- 2. RLS + grants
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['push_devices', 'push_deliveries']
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
grant select, insert, update, delete on public.push_devices to app_backend;
grant select, insert, update, delete on public.push_deliveries to app_backend;

-- ---------------------------------------------------------------------------
-- 3. The sender's narrow cross-tenant read (tenant ids only), pattern of app.stockout_due_tenants()
-- ---------------------------------------------------------------------------
drop policy if exists push_devices_provisioner_select on public.push_devices;
create policy push_devices_provisioner_select on public.push_devices
  for select to saas_platform_provisioner using (true);
grant select on public.push_devices to saas_platform_provisioner;
drop policy if exists push_devices_provisioner_update on public.push_devices;
create policy push_devices_provisioner_update on public.push_devices
  for update to saas_platform_provisioner using (true) with check (true);
grant update (disabled, disabled_reason, updated_at) on public.push_devices to saas_platform_provisioner;

create or replace function app.push_active_tenants()
returns setof uuid
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select distinct d.tenant_id
    from public.push_devices d
    join public.tenants t on t.id = d.tenant_id and t.status = 'active'
   where not d.disabled
   order by d.tenant_id
$$;
comment on function app.push_active_tenants() is
  'Active tenants with at least one enabled push device. Tenant ids only.';
revoke all on function app.push_active_tenants() from public;
do $$
declare
  v_granted boolean := false;
begin
  if not has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE') then
    grant create on schema app to saas_platform_provisioner;
    v_granted := true;
  end if;
  alter function app.push_active_tenants() owner to saas_platform_provisioner;
  if v_granted then
    revoke create on schema app from saas_platform_provisioner;
  end if;
end
$$;
revoke execute on function app.push_active_tenants() from anon, authenticated;
grant execute on function app.push_active_tenants() to app_backend;

create or replace function app.push_release_endpoint(p_user_id uuid, p_endpoint text, p_auth text)
returns integer
language plpgsql
volatile
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_changed integer := 0;
begin
  if app.current_tenant_id() is null or p_user_id is null or p_endpoint is null or p_auth is null then
    return 0;
  end if;
  -- The auth secret of the subscription proves that the caller is that browser: an endpoint alone, or
  -- a wrong secret, matches no row. The caller's own rows (any business) are never touched.
  update public.push_devices x
     set disabled = true, disabled_reason = 'other_member', updated_at = pg_catalog.now()
   where x.endpoint = p_endpoint and x.auth = p_auth and not x.disabled
     and x.user_id <> p_user_id;  -- the same person's other businesses stay on
  get diagnostics v_changed = row_count;
  return v_changed;
end
$$;
comment on function app.push_release_endpoint(uuid, text, text) is
  'Switches off every other member''s enabled row for one browser endpoint (any business). Count only.';
revoke all on function app.push_release_endpoint(uuid, text, text) from public;
do $$
declare
  v_granted boolean := false;
begin
  if not has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE') then
    grant create on schema app to saas_platform_provisioner;
    v_granted := true;
  end if;
  alter function app.push_release_endpoint(uuid, text, text) owner to saas_platform_provisioner;
  if v_granted then
    revoke create on schema app from saas_platform_provisioner;
  end if;
end
$$;
revoke execute on function app.push_release_endpoint(uuid, text, text) from anon, authenticated;
grant execute on function app.push_release_endpoint(uuid, text, text) to app_backend;

-- ---------------------------------------------------------------------------
-- 4. Self-check
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['push_devices', 'push_deliveries']
  loop
    if not exists (select 1 from pg_catalog.pg_class
                    where oid = ('public.' || t)::regclass and relrowsecurity and relforcerowsecurity) then
      raise exception using errcode = '23514',
        message = '0078 self-check: row level security is not enabled and forced on ' || t;
    end if;
    if pg_catalog.has_table_privilege('app_backend', 'public.' || t, 'truncate')
       or not pg_catalog.has_table_privilege('app_backend', 'public.' || t, 'select')
       or not pg_catalog.has_table_privilege('app_backend', 'public.' || t, 'insert')
       or not pg_catalog.has_table_privilege('app_backend', 'public.' || t, 'update')
       or not pg_catalog.has_table_privilege('app_backend', 'public.' || t, 'delete') then
      raise exception using errcode = '23514',
        message = '0078 self-check: app_backend must hold select/insert/update/delete and nothing more on ' || t;
    end if;
    if pg_catalog.has_table_privilege('anon', 'public.' || t, 'select')
       or pg_catalog.has_table_privilege('authenticated', 'public.' || t, 'select') then
      raise exception using errcode = '23514',
        message = '0078 self-check: an exposed role can read ' || t;
    end if;
  end loop;
  if (select count(*) from pg_catalog.pg_policies
       where schemaname = 'public' and tablename = 'push_deliveries') <> 1
     or (select count(*) from pg_catalog.pg_policies
          where schemaname = 'public' and tablename = 'push_devices') <> 3 then
    raise exception using errcode = '23514',
      message = '0078 self-check: unexpected policy count';
  end if;
  if (select count(*) from public.push_devices) <> 0 or (select count(*) from public.push_deliveries) <> 0 then
    raise exception using errcode = '23514',
      message = '0078 self-check: the new tables must start empty (no backfill)';
  end if;
  if not pg_catalog.has_function_privilege('app_backend', 'app.push_active_tenants()', 'execute')
     or pg_catalog.has_function_privilege('anon', 'app.push_active_tenants()', 'execute')
     or pg_catalog.has_function_privilege('authenticated', 'app.push_active_tenants()', 'execute')
     or not pg_catalog.has_function_privilege('app_backend', 'app.push_release_endpoint(uuid,text,text)', 'execute')
     or pg_catalog.has_function_privilege('anon', 'app.push_release_endpoint(uuid,text,text)', 'execute')
     or pg_catalog.has_function_privilege('authenticated', 'app.push_release_endpoint(uuid,text,text)', 'execute') then
    raise exception using errcode = '23514',
      message = '0078 self-check: wrong execute privileges on app.push_active_tenants()';
  end if;
end
$$;
