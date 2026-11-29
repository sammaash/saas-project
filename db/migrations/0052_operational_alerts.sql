-- ============================================================================
-- 0052 -- operational alerts and worker heartbeats (S6-11, J7; Q-W3)
-- ============================================================================
-- S6 migration programme. Normative basis:
--   * QW3_ALERTING_PROPOSAL.md sections 2-6 (record, persist, notify; dedupe, escalation,
--     acknowledgement; heartbeat);
--   * owner decisions of 29 Nov 2026: OD-QW3-1 (Resend email + operator WhatsApp),
--     OD-QW3-2 (the operational_alerts table), OD-QW3-3 (external heartbeat check), and the
--     S6-11 implementation authorisation;
--   * S6_11_ALERTING/S6_11_PLAN.md stage A.
--
-- Model. An alert is identified by (code, tenant or platform, dedupe_key). While it is not
-- resolved there is exactly one row per identity; a repeat only bumps last_seen_at and
-- occurrence_count. Acknowledging stops re-notification; a new occurrence after 'resolved'
-- opens a NEW row (the resolved row stays as history). Rows carry no free text: the code is an
-- identifier, the dedupe key is an opaque token (ids or hashes chosen by the worker), and the
-- rest is timestamps, counters and state. Message bodies, phone numbers and email addresses
-- never belong here (v10 section 6.5).
--
--   1. public.operational_alerts and public.worker_heartbeats: RLS enabled and forced, no
--      grant to any client-facing or backend role; only the provisioner (the owner of every
--      function below) can touch them.
--   2. Worker API (app_backend): app.raise_operational_alert, app.clear_operational_alert,
--      app.operational_alerts_due, app.mark_operational_alert_notified,
--      app.record_worker_heartbeat. The tenant of a tenant-scoped alert is ALWAYS
--      app.current_tenant_id(); it is never an argument.
--   3. Web health API (app_backend): app.worker_heartbeat_age_s() -> one number.
--   4. Dashboard API (saas_platform_admin, 0021 contract): app.platform_list_operational_alerts,
--      app.platform_acknowledge_operational_alert, app.platform_resolve_operational_alert.
--      Each calls app.require_platform_admin() first and audits every change.
--   5. Ownership and EXECUTE grants: SECURITY DEFINER, owner saas_platform_provisioner, pinned
--      search_path, PUBLIC revoked; each function executable by exactly one role.
--   6. One audit_log insert policy for the provisioner: a PLATFORM alert (tenant_id null) is
--      acknowledged/resolved with a tenant-less audit row, which neither 0013's provisioner
--      policy (tenant_id not null) nor 0043's global one (directory.% and password reset only)
--      admits. The new policy admits exactly those two actions on entity 'operational_alert'.
--
-- Compatibility: additive only. No existing table, function, grant or policy changes; the one
-- new policy on public.audit_log widens nothing for any role but the provisioner, and only for
-- the two tenant-less alert actions. CREATE POLICY takes ACCESS EXCLUSIVE on audit_log for the
-- (short) transaction. The live release never calls these functions.
-- ============================================================================

-- 0. Preflight: the 0021 platform helpers and the provisioner role this builds on.
do $$
begin
  if to_regprocedure('app.require_platform_admin()') is null
     or to_regprocedure('app.current_user_id()') is null
     or not exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_platform_provisioner')
     or not exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_platform_admin')
     or not exists (select 1 from pg_catalog.pg_roles where rolname = 'app_backend') then
    raise exception using errcode = '55000',
      message = '0052 preflight: app.require_platform_admin(), app.current_user_id() and the platform roles must exist';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Tables
-- ---------------------------------------------------------------------------
create table public.operational_alerts (
  id               uuid primary key default gen_random_uuid(),
  code             text not null,
  severity         text not null,
  -- NULL = a platform alert (for example worker_heartbeat_missing); otherwise the tenant whose
  -- context raised it. Deleting a tenant removes its alerts.
  tenant_id        uuid references public.tenants (id) on delete cascade,
  dedupe_key       text not null,
  state            text not null default 'open',
  first_seen_at    timestamptz not null default now(),
  last_seen_at     timestamptz not null default now(),
  occurrence_count bigint not null default 1,
  -- 0 = never notified, 1 = first notification, 2 = re-sent (30 min), 3 = ESCALATED (2 h).
  notified_level   smallint not null default 0,
  last_notified_at timestamptz,
  acknowledged_at  timestamptz,
  acknowledged_by  uuid,
  resolved_at      timestamptz,
  resolved_by      uuid,
  constraint operational_alerts_code_format check (code ~ '^[a-z][a-z0-9_]{2,63}$'),
  constraint operational_alerts_severity check (severity in ('critical', 'warning', 'info')),
  constraint operational_alerts_dedupe_key_format check (dedupe_key ~ '^[A-Za-z0-9:._-]{1,128}$'),
  constraint operational_alerts_state check (state in ('open', 'acknowledged', 'resolved')),
  constraint operational_alerts_count check (occurrence_count >= 1),
  constraint operational_alerts_level check (notified_level between 0 and 3),
  constraint operational_alerts_notified_pair check ((notified_level = 0) = (last_notified_at is null)),
  constraint operational_alerts_seen_order check (last_seen_at >= first_seen_at),
  constraint operational_alerts_ack_pair check (
    (state = 'open' and acknowledged_at is null and resolved_at is null)
    or (state = 'acknowledged' and acknowledged_at is not null and resolved_at is null)
    or (state = 'resolved' and resolved_at is not null))
);

-- One unresolved row per identity (the platform scope is the all-zero uuid in the key).
create unique index operational_alerts_unresolved_key
  on public.operational_alerts (code, coalesce(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid), dedupe_key)
  where state <> 'resolved';
create index operational_alerts_open_idx
  on public.operational_alerts (first_seen_at) where state = 'open';
create index operational_alerts_tenant_idx on public.operational_alerts (tenant_id);

create table public.worker_heartbeats (
  worker_id         text primary key,
  last_heartbeat_at timestamptz not null default now(),
  constraint worker_heartbeats_id_format check (worker_id ~ '^[A-Za-z0-9:._-]{1,128}$')
);

alter table public.operational_alerts enable row level security;
alter table public.operational_alerts force row level security;
alter table public.worker_heartbeats enable row level security;
alter table public.worker_heartbeats force row level security;

revoke all on public.operational_alerts from public, anon, authenticated, app_backend, saas_platform_admin;
revoke all on public.worker_heartbeats from public, anon, authenticated, app_backend, saas_platform_admin;
do $$
begin
  -- Supabase default privileges grant every new public table to service_role (see 0041).
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    execute 'revoke all on public.operational_alerts from service_role';
    execute 'revoke all on public.worker_heartbeats from service_role';
  end if;
end
$$;

grant select, insert, update on public.operational_alerts to saas_platform_provisioner;
grant select, insert, update on public.worker_heartbeats to saas_platform_provisioner;

create policy operational_alerts_provisioner_all on public.operational_alerts
  for all to saas_platform_provisioner using (true) with check (true);
create policy worker_heartbeats_provisioner_all on public.worker_heartbeats
  for all to saas_platform_provisioner using (true) with check (true);

-- Section 6 (see the header): tenant-less audit rows for platform alert acknowledge/resolve only.
create policy audit_log_platform_provisioner_insert_alert on public.audit_log
  for insert to saas_platform_provisioner
  with check (
    tenant_id is null
    and entity_type = 'operational_alert'
    and action in ('operational_alert.acknowledged', 'operational_alert.resolved')
  );

-- ---------------------------------------------------------------------------
-- 2. Worker API (app_backend)
-- ---------------------------------------------------------------------------
create or replace function app.raise_operational_alert(
  p_code text,
  p_severity text,
  p_dedupe_key text,
  p_platform boolean default false
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  scope uuid;
  alert_id uuid;
begin
  if p_code is null or p_code !~ '^[a-z][a-z0-9_]{2,63}$' then
    raise exception using errcode = '23514', message = 'operational_alert: code must match ^[a-z][a-z0-9_]{2,63}$';
  end if;
  if p_severity is null or p_severity not in ('critical', 'warning', 'info') then
    raise exception using errcode = '23514', message = 'operational_alert: severity must be critical, warning or info';
  end if;
  if p_dedupe_key is null or p_dedupe_key !~ '^[A-Za-z0-9:._-]{1,128}$' then
    raise exception using errcode = '23514', message = 'operational_alert: dedupe_key must be an opaque token of 1-128 characters';
  end if;
  if coalesce(p_platform, false) then
    scope := null;
  else
    scope := app.current_tenant_id();
    if scope is null then
      raise exception using errcode = '42501', message = 'operational_alert: a tenant alert needs the tenant context';
    end if;
  end if;

  insert into public.operational_alerts (code, severity, tenant_id, dedupe_key)
  values (p_code, p_severity, scope, p_dedupe_key)
  on conflict (code, coalesce(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid), dedupe_key)
    where state <> 'resolved'
  do update set
    last_seen_at = greatest(public.operational_alerts.last_seen_at, now()),
    occurrence_count = public.operational_alerts.occurrence_count + 1,
    -- a repeat may raise the severity, never lower it
    severity = case
      when array_position(array['info', 'warning', 'critical'], excluded.severity)
           > array_position(array['info', 'warning', 'critical'], public.operational_alerts.severity)
      then excluded.severity else public.operational_alerts.severity end
  returning id into alert_id;
  return alert_id;
end;
$$;

-- Automatic resolution of a state-derived alert once its condition has cleared.
create or replace function app.clear_operational_alert(
  p_code text,
  p_dedupe_key text,
  p_platform boolean default false
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  scope uuid;
  cleared integer;
begin
  -- Same input contract as raise_operational_alert (srg R1-1).
  if p_code is null or p_code !~ '^[a-z][a-z0-9_]{2,63}$' then
    raise exception using errcode = '23514', message = 'operational_alert: code must match ^[a-z][a-z0-9_]{2,63}$';
  end if;
  if p_dedupe_key is null or p_dedupe_key !~ '^[A-Za-z0-9:._-]{1,128}$' then
    raise exception using errcode = '23514', message = 'operational_alert: dedupe_key must be an opaque token of 1-128 characters';
  end if;
  if coalesce(p_platform, false) then
    scope := null;
  else
    scope := app.current_tenant_id();
    if scope is null then
      raise exception using errcode = '42501', message = 'operational_alert: a tenant alert needs the tenant context';
    end if;
  end if;
  update public.operational_alerts a
     set state = 'resolved', resolved_at = now(), resolved_by = null
   where a.code = p_code and a.dedupe_key = p_dedupe_key and a.state <> 'resolved'
     and a.tenant_id is not distinct from scope;
  get diagnostics cleared = row_count;
  return cleared;
end;
$$;

-- Notification metadata of OPEN critical/warning alerts (no free text exists to return).
create or replace function app.operational_alerts_due(p_limit integer default 200)
returns table (
  id uuid, code text, severity text, tenant_id uuid, occurrence_count bigint,
  first_seen_at timestamptz, last_seen_at timestamptz, notified_level smallint,
  last_notified_at timestamptz
)
language sql
stable
security definer
set search_path = pg_catalog, public, pg_temp
as $$
  select a.id, a.code, a.severity, a.tenant_id, a.occurrence_count, a.first_seen_at,
         a.last_seen_at, a.notified_level, a.last_notified_at
    from public.operational_alerts a
   where a.state = 'open' and a.severity in ('critical', 'warning') and a.notified_level < 3
   order by a.first_seen_at, a.id
   limit least(greatest(coalesce(p_limit, 200), 1), 1000)
$$;

-- Record a notification. Levels only move forward, and only while the alert is open, so two
-- workers cannot both record the same level (the second gets false and does not send again).
create or replace function app.mark_operational_alert_notified(p_id uuid, p_level smallint)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp
as $$
begin
  if p_level is null or p_level not between 1 and 3 then
    raise exception using errcode = '23514', message = 'operational_alert: notification level must be 1, 2 or 3';
  end if;
  update public.operational_alerts a
     set notified_level = p_level, last_notified_at = now()
   where a.id = p_id and a.state = 'open' and a.notified_level < p_level;
  return found;
end;
$$;

create or replace function app.record_worker_heartbeat(p_worker_id text)
returns void
language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp
as $$
begin
  if p_worker_id is null or p_worker_id !~ '^[A-Za-z0-9:._-]{1,128}$' then
    raise exception using errcode = '23514', message = 'operational_alert: worker id must be a token of 1-128 characters';
  end if;
  insert into public.worker_heartbeats (worker_id, last_heartbeat_at)
  values (p_worker_id, now())
  on conflict (worker_id) do update set last_heartbeat_at = greatest(public.worker_heartbeats.last_heartbeat_at, now());
end;
$$;

-- ---------------------------------------------------------------------------
-- 3. Web health API (app_backend): seconds since the newest heartbeat, NULL if none.
-- ---------------------------------------------------------------------------
create or replace function app.worker_heartbeat_age_s()
returns double precision
language sql
stable
security definer
set search_path = pg_catalog, public, pg_temp
as $$
  select extract(epoch from (now() - max(h.last_heartbeat_at)))::double precision
    from public.worker_heartbeats h
$$;

-- ---------------------------------------------------------------------------
-- 4. Dashboard API (saas_platform_admin; 0021 contract)
-- ---------------------------------------------------------------------------
create or replace function app.platform_list_operational_alerts(
  p_state text default null,
  p_limit integer default 200
)
returns table (
  id uuid, code text, severity text, tenant_id uuid, tenant_name text, dedupe_key text,
  state text, first_seen_at timestamptz, last_seen_at timestamptz, occurrence_count bigint,
  notified_level smallint, last_notified_at timestamptz, acknowledged_at timestamptz,
  acknowledged_by uuid, resolved_at timestamptz, resolved_by uuid
)
language plpgsql
stable
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
begin
  perform app.require_platform_admin();
  if p_state is not null and p_state not in ('open', 'acknowledged', 'resolved', 'unresolved') then
    raise exception using errcode = '22023', message = 'operational_alert: unknown state filter';
  end if;
  return query
    select a.id, a.code, a.severity, a.tenant_id, t.name, a.dedupe_key, a.state, a.first_seen_at,
           a.last_seen_at, a.occurrence_count, a.notified_level, a.last_notified_at,
           a.acknowledged_at, a.acknowledged_by, a.resolved_at, a.resolved_by
      from public.operational_alerts a
      left join public.tenants t on t.id = a.tenant_id
     where p_state is null
        or (p_state = 'unresolved' and a.state <> 'resolved')
        or a.state = p_state
     order by (a.state = 'resolved'),
              array_position(array['critical', 'warning', 'info'], a.severity),
              a.last_seen_at desc, a.id
     limit least(greatest(coalesce(p_limit, 200), 1), 1000);
end;
$$;

create or replace function app.platform_acknowledge_operational_alert(p_id uuid)
returns void
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  changed public.operational_alerts%rowtype;
begin
  perform app.require_platform_admin();
  update public.operational_alerts a
     set state = 'acknowledged', acknowledged_at = now(), acknowledged_by = app.current_user_id()
   where a.id = p_id and a.state = 'open'
  returning * into changed;
  if not found then
    raise exception using errcode = 'P0002', message = 'operational_alert: no open alert with that id';
  end if;
  insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type, entity_id, metadata)
  values (changed.tenant_id, app.current_user_id(), 'platform', 'operational_alert.acknowledged',
          'operational_alert', changed.id::text,
          jsonb_build_object('code', changed.code, 'severity', changed.severity));
end;
$$;

create or replace function app.platform_resolve_operational_alert(p_id uuid)
returns void
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  changed public.operational_alerts%rowtype;
begin
  perform app.require_platform_admin();
  update public.operational_alerts a
     set state = 'resolved', resolved_at = now(), resolved_by = app.current_user_id()
   where a.id = p_id and a.state in ('open', 'acknowledged')
  returning * into changed;
  if not found then
    raise exception using errcode = 'P0002', message = 'operational_alert: no unresolved alert with that id';
  end if;
  insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type, entity_id, metadata)
  values (changed.tenant_id, app.current_user_id(), 'platform', 'operational_alert.resolved',
          'operational_alert', changed.id::text,
          jsonb_build_object('code', changed.code, 'severity', changed.severity));
end;
$$;

-- ---------------------------------------------------------------------------
-- 5. Ownership and EXECUTE grants (0021 contract: provisioner-owned, one caller role each)
-- ---------------------------------------------------------------------------
grant create on schema app to saas_platform_provisioner;
alter function app.raise_operational_alert(text, text, text, boolean) owner to saas_platform_provisioner;
alter function app.clear_operational_alert(text, text, boolean) owner to saas_platform_provisioner;
alter function app.operational_alerts_due(integer) owner to saas_platform_provisioner;
alter function app.mark_operational_alert_notified(uuid, smallint) owner to saas_platform_provisioner;
alter function app.record_worker_heartbeat(text) owner to saas_platform_provisioner;
alter function app.worker_heartbeat_age_s() owner to saas_platform_provisioner;
alter function app.platform_list_operational_alerts(text, integer) owner to saas_platform_provisioner;
alter function app.platform_acknowledge_operational_alert(uuid) owner to saas_platform_provisioner;
alter function app.platform_resolve_operational_alert(uuid) owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;

do $$
declare
  fn text;
  r text;
begin
  foreach fn in array array[
    'app.raise_operational_alert(text, text, text, boolean)',
    'app.clear_operational_alert(text, text, boolean)',
    'app.operational_alerts_due(integer)',
    'app.mark_operational_alert_notified(uuid, smallint)',
    'app.record_worker_heartbeat(text)',
    'app.worker_heartbeat_age_s()',
    'app.platform_list_operational_alerts(text, integer)',
    'app.platform_acknowledge_operational_alert(uuid)',
    'app.platform_resolve_operational_alert(uuid)']
  loop
    execute format('revoke all on function %s from public', fn);
    foreach r in array array['anon', 'authenticated', 'service_role', 'app_backend', 'saas_platform_admin']
    loop
      if exists (select 1 from pg_catalog.pg_roles where rolname = r) then
        execute format('revoke all on function %s from %I', fn, r);
      end if;
    end loop;
  end loop;
end
$$;

grant execute on function app.raise_operational_alert(text, text, text, boolean) to app_backend;
grant execute on function app.clear_operational_alert(text, text, boolean) to app_backend;
grant execute on function app.operational_alerts_due(integer) to app_backend;
grant execute on function app.mark_operational_alert_notified(uuid, smallint) to app_backend;
grant execute on function app.record_worker_heartbeat(text) to app_backend;
grant execute on function app.worker_heartbeat_age_s() to app_backend;
grant execute on function app.platform_list_operational_alerts(text, integer) to saas_platform_admin;
grant execute on function app.platform_acknowledge_operational_alert(uuid) to saas_platform_admin;
grant execute on function app.platform_resolve_operational_alert(uuid) to saas_platform_admin;

comment on table public.operational_alerts is
  'J7 operational alerts (Q-W3). Platform-only: no direct grant; access through the app.*operational_alert* functions. No free text, no personal data.';
comment on table public.worker_heartbeats is
  'Last heartbeat per worker id (J7). Read only through app.worker_heartbeat_age_s().';
comment on function app.raise_operational_alert(text, text, text, boolean) is
  'Record an alert occurrence; tenant from app.current_tenant_id() (or platform when p_platform). Dedupes unresolved rows.';
comment on function app.worker_heartbeat_age_s() is
  'Seconds since the newest worker heartbeat (NULL when none) for the web health endpoint.';
