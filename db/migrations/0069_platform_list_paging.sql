-- ============================================================================
-- 0069 -- Platform list paging inside the database: tenants and operational alerts (T1038)
-- ============================================================================
-- NOT applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. It must never be applied to a shared or production database by the task.
--
-- Why. T1031 added keyset paging to the platform-admin lists, but the two security-definer list
-- functions still build their whole result inside PostgreSQL, and the alert function stops at
-- 1,000 rows (older alerts were unreachable). This migration adds a paged OVERLOAD of each:
--
--   app.platform_list_tenants(p_status, p_after_created_at, p_after_name, p_after_id,
--                             p_backward, p_limit)
--   app.platform_list_operational_alerts(p_state, p_after_resolved, p_after_rank,
--                             p_after_last_seen_at, p_after_id, p_backward, p_limit)
--
-- The keyset predicate and the LIMIT run INSIDE the function, in T1031's order (id is the last
-- tie-break):
--   tenants  created_at desc, name asc, id asc
--   alerts   resolved flag asc (0 = open/acknowledged, 1 = resolved), severity rank asc (critical 1, warning 2, info 3),
--            last_seen_at desc, id asc
-- With no cursor (p_after_id null) the function returns the first page. p_backward = true returns
-- the page BEFORE the cursor, rows in reverse sort order (the caller reverses them, exactly as
-- saas/paging.py already does). p_limit is clamped to 1..201 (a 200-row page plus the extra row
-- that says whether another page exists). A partly filled cursor is refused (22023).
-- Each page is cut by one ordered, limited index range per key level (a "union of ranges"
-- keyset), so a deep page costs the same as the first. Tenant counts and the alert tenant name
-- are computed only for the page's rows.
--
-- Unchanged: authorization (app.require_platform_admin() is the first statement, so a
-- non-platform role is refused exactly as before), ownership (saas_platform_provisioner),
-- SECURITY DEFINER with a pinned search_path, PUBLIC revoked, EXECUTE only to
-- saas_platform_admin. The OLD signatures app.platform_list_tenants(uuid, text) and
-- app.platform_list_operational_alerts(text, integer) are kept as they are (nothing is dropped
-- or replaced); the argument lists differ, so existing calls resolve to the old functions.
--
-- Also here (additive, so a deep page - filtered or not - does not scan or skip rows): four plain
-- indexes whose column order is exactly the sort above, one pair per filter shape. They hold no
-- new data and change no behaviour. The alert indexes use a CASE expression because
-- array_position() is not immutable. Each filter is a leading index column / equality, and the
-- function has one query branch per shape so the planner can use it (a "p_status is null or ..."
-- predicate cannot be indexed):
--   tenants, no status filter     public.tenants_list_order_idx         (created_at desc, name, id)
--   tenants, ?status=<x>          public.tenants_list_status_order_idx  (status, created_at desc, name, id)
--   alerts, null / 'unresolved'   public.operational_alerts_list_order_idx
--                                   (resolved flag, severity rank, last_seen_at desc, id)
--                                 ('unresolved' reads only flag 0; null reads flag 0 then 1)
--   alerts, open / acknowledged / resolved
--                                 public.operational_alerts_list_state_idx
--                                   (state, severity rank, last_seen_at desc, id)
-- With an exact state the resolved flag is constant, so the cursor's flag is not needed.
--
-- Schema privileges: the migration does not leave app.CREATE changed for saas_platform_provisioner
-- (it is granted only if the role lacked it, for the ownership change, and revoked again only then).
--
-- Locking: CREATE INDEX takes a SHARE lock (writes wait, reads continue) for the length of the
-- build; both tables are small (thousands of rows), so this is momentary.
--
-- ROLLBACK NOTE: nothing existing is touched, so rolling back is a NEW forward migration:
--     drop function app.platform_list_tenants(text, timestamptz, text, uuid, boolean, integer);
--     drop function app.platform_list_operational_alerts(text, boolean, integer, timestamptz, uuid,
--                                                       boolean, integer);
--     drop index public.tenants_list_order_idx;
--     drop index public.tenants_list_status_order_idx;
--     drop index public.operational_alerts_list_order_idx;
--     drop index public.operational_alerts_list_state_idx;
-- and the application then needs the previous release (it calls the new overloads).
-- ============================================================================

-- 0. Preflight: the 0021 / 0052 objects this builds on.
do $$
begin
  if to_regprocedure('app.require_platform_admin()') is null
     or to_regprocedure('app.platform_list_tenants(uuid, text)') is null
     or to_regprocedure('app.platform_list_operational_alerts(text, integer)') is null
     or not exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_platform_provisioner')
     or not exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_platform_admin') then
    raise exception using errcode = '55000',
      message = '0069 preflight: 0021 and 0052 (platform list functions and roles) must be applied first';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Indexes in the list order
-- ---------------------------------------------------------------------------
create index if not exists tenants_list_order_idx
  on public.tenants (created_at desc, name, id);

create index if not exists tenants_list_status_order_idx
  on public.tenants (status, created_at desc, name, id);

create index if not exists operational_alerts_list_state_idx
  on public.operational_alerts (
    state,
    (case severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end),
    last_seen_at desc,
    id);

create index if not exists operational_alerts_list_order_idx
  on public.operational_alerts (
    (case when state = 'resolved' then 1 else 0 end),
    (case severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end),
    last_seen_at desc,
    id);

-- ---------------------------------------------------------------------------
-- 2. Paged tenants
-- ---------------------------------------------------------------------------
create or replace function app.platform_list_tenants(
  p_status text,
  p_after_created_at timestamptz,
  p_after_name text,
  p_after_id uuid,
  p_backward boolean,
  p_limit integer
)
returns table (
  id uuid,
  name text,
  slug text,
  status text,
  created_at timestamptz,
  updated_at timestamptz,
  product_count bigint,
  active_variant_count bigint,
  owner_count bigint,
  channel_status text,
  subscription_status text
)
language plpgsql
stable
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  v_limit integer := least(greatest(coalesce(p_limit, 50), 1), 201);
begin
  perform app.require_platform_admin();
  if (p_after_id is null) <> (p_after_created_at is null)
     or (p_after_id is null) <> (p_after_name is null) then
    raise exception using errcode = '22023', message = 'platform_list_tenants: incomplete page cursor';
  end if;

  if p_status is null then
    if not coalesce(p_backward, false) then
    return query
    select pg.id, pg.name, pg.slug, pg.status, pg.created_at, pg.updated_at,
           (select count(*) from public.products p where p.tenant_id = pg.id),
           (select count(*) from public.product_variants v where v.tenant_id = pg.id and v.is_active),
           (select count(*) from public.tenant_users u
             where u.tenant_id = pg.id and u.role = 'owner' and u.status = 'active'),
           (select c.status from public.tenant_channels c
             where c.tenant_id = pg.id order by c.is_default desc, c.created_at limit 1),
           (select s.status from public.subscriptions s
             where s.tenant_id = pg.id
               and s.status in ('trial', 'active', 'past_due', 'suspended') limit 1)
      from (
        select u.id, u.name, u.slug, u.status, u.created_at, u.updated_at
          from (
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is null
        order by t.created_at desc, t.name, t.id
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is not null
          and t.created_at < p_after_created_at
        order by t.created_at desc, t.name, t.id
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name > p_after_name
        order by t.created_at desc, t.name, t.id
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name = p_after_name
          and t.id > p_after_id
        order by t.created_at desc, t.name, t.id
        limit v_limit)
          ) u
         order by u.created_at desc, u.name, u.id
         limit v_limit
      ) pg
     order by pg.created_at desc, pg.name, pg.id;

    else
    return query
    select pg.id, pg.name, pg.slug, pg.status, pg.created_at, pg.updated_at,
           (select count(*) from public.products p where p.tenant_id = pg.id),
           (select count(*) from public.product_variants v where v.tenant_id = pg.id and v.is_active),
           (select count(*) from public.tenant_users u
             where u.tenant_id = pg.id and u.role = 'owner' and u.status = 'active'),
           (select c.status from public.tenant_channels c
             where c.tenant_id = pg.id order by c.is_default desc, c.created_at limit 1),
           (select s.status from public.subscriptions s
             where s.tenant_id = pg.id
               and s.status in ('trial', 'active', 'past_due', 'suspended') limit 1)
      from (
        select u.id, u.name, u.slug, u.status, u.created_at, u.updated_at
          from (
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is null
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is not null
          and t.created_at > p_after_created_at
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name < p_after_name
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name = p_after_name
          and t.id < p_after_id
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
          ) u
         order by u.created_at asc, u.name desc, u.id desc
         limit v_limit
      ) pg
     order by pg.created_at asc, pg.name desc, pg.id desc;

    end if;
  else
    if not coalesce(p_backward, false) then
    return query
    select pg.id, pg.name, pg.slug, pg.status, pg.created_at, pg.updated_at,
           (select count(*) from public.products p where p.tenant_id = pg.id),
           (select count(*) from public.product_variants v where v.tenant_id = pg.id and v.is_active),
           (select count(*) from public.tenant_users u
             where u.tenant_id = pg.id and u.role = 'owner' and u.status = 'active'),
           (select c.status from public.tenant_channels c
             where c.tenant_id = pg.id order by c.is_default desc, c.created_at limit 1),
           (select s.status from public.subscriptions s
             where s.tenant_id = pg.id
               and s.status in ('trial', 'active', 'past_due', 'suspended') limit 1)
      from (
        select u.id, u.name, u.slug, u.status, u.created_at, u.updated_at
          from (
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is null
        order by t.created_at desc, t.name, t.id
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is not null
          and t.created_at < p_after_created_at
        order by t.created_at desc, t.name, t.id
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name > p_after_name
        order by t.created_at desc, t.name, t.id
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name = p_after_name
          and t.id > p_after_id
        order by t.created_at desc, t.name, t.id
        limit v_limit)
          ) u
         order by u.created_at desc, u.name, u.id
         limit v_limit
      ) pg
     order by pg.created_at desc, pg.name, pg.id;

    else
    return query
    select pg.id, pg.name, pg.slug, pg.status, pg.created_at, pg.updated_at,
           (select count(*) from public.products p where p.tenant_id = pg.id),
           (select count(*) from public.product_variants v where v.tenant_id = pg.id and v.is_active),
           (select count(*) from public.tenant_users u
             where u.tenant_id = pg.id and u.role = 'owner' and u.status = 'active'),
           (select c.status from public.tenant_channels c
             where c.tenant_id = pg.id order by c.is_default desc, c.created_at limit 1),
           (select s.status from public.subscriptions s
             where s.tenant_id = pg.id
               and s.status in ('trial', 'active', 'past_due', 'suspended') limit 1)
      from (
        select u.id, u.name, u.slug, u.status, u.created_at, u.updated_at
          from (
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is null
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is not null
          and t.created_at > p_after_created_at
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name < p_after_name
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
      union all
      (select t.id, t.name, t.slug, t.status, t.created_at, t.updated_at
         from public.tenants t
        where t.status = p_status
          and p_after_id is not null
          and t.created_at = p_after_created_at
          and t.name = p_after_name
          and t.id < p_after_id
        order by t.created_at asc, t.name desc, t.id desc
        limit v_limit)
          ) u
         order by u.created_at asc, u.name desc, u.id desc
         limit v_limit
      ) pg
     order by pg.created_at asc, pg.name desc, pg.id desc;

    end if;
  end if;
end;
$$;

-- ---------------------------------------------------------------------------
-- 3. Paged operational alerts
-- ---------------------------------------------------------------------------
create or replace function app.platform_list_operational_alerts(
  p_state text,
  p_after_resolved boolean,
  p_after_rank integer,
  p_after_last_seen_at timestamptz,
  p_after_id uuid,
  p_backward boolean,
  p_limit integer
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
declare
  v_limit integer := least(greatest(coalesce(p_limit, 50), 1), 201);
  -- The resolved flag (0/1) as an integer, so the planner keeps matching it to the index column.
  v_after_flag integer := p_after_resolved::integer;
  -- State filters that can only match one side of the flag read only that side of the index.
  v_min_flag integer := case when p_state = 'resolved' then 1 else 0 end;
  v_max_flag integer := case when p_state is null or p_state = 'resolved' then 1 else 0 end;
begin
  perform app.require_platform_admin();
  if p_state is not null and p_state not in ('open', 'acknowledged', 'resolved', 'unresolved') then
    raise exception using errcode = '22023', message = 'operational_alert: unknown state filter';
  end if;
  if (p_after_id is null) <> (p_after_resolved is null)
     or (p_after_id is null) <> (p_after_rank is null)
     or (p_after_id is null) <> (p_after_last_seen_at is null) then
    raise exception using errcode = '22023', message = 'operational_alert: incomplete page cursor';
  end if;

  if p_state in ('open', 'acknowledged', 'resolved') then
    -- exact state: read the (state, severity rank, last_seen_at desc, id) index
    if not coalesce(p_backward, false) then
    return query
    select pg.id, pg.code, pg.severity, pg.tenant_id,
           (select t.name from public.tenants t where t.id = pg.tenant_id), pg.dedupe_key, pg.state,
           pg.first_seen_at, pg.last_seen_at, pg.occurrence_count, pg.notified_level,
           pg.last_notified_at, pg.acknowledged_at, pg.acknowledged_by, pg.resolved_at, pg.resolved_by
      from (
        select u.*
          from (
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is null
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is not null
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end > p_after_rank
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is not null
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at < p_after_last_seen_at
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is not null
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at = p_after_last_seen_at
          and a.id > p_after_id
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
          ) u
         order by u.rank, u.last_seen_at desc, u.id
         limit v_limit
      ) pg
     order by pg.rank, pg.last_seen_at desc, pg.id;

    else
    return query
    select pg.id, pg.code, pg.severity, pg.tenant_id,
           (select t.name from public.tenants t where t.id = pg.tenant_id), pg.dedupe_key, pg.state,
           pg.first_seen_at, pg.last_seen_at, pg.occurrence_count, pg.notified_level,
           pg.last_notified_at, pg.acknowledged_at, pg.acknowledged_by, pg.resolved_at, pg.resolved_by
      from (
        select u.*
          from (
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is null
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is not null
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end < p_after_rank
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is not null
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at > p_after_last_seen_at
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where a.state = p_state
          and p_after_id is not null
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at = p_after_last_seen_at
          and a.id < p_after_id
        order by (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
          ) u
         order by u.rank desc, u.last_seen_at asc, u.id desc
         limit v_limit
      ) pg
     order by pg.rank desc, pg.last_seen_at asc, pg.id desc;

    end if;
  else
    -- null or 'unresolved': one or both sides of the (resolved flag, rank, last_seen_at desc, id) index
    if not coalesce(p_backward, false) then
    return query
    select pg.id, pg.code, pg.severity, pg.tenant_id,
           (select t.name from public.tenants t where t.id = pg.tenant_id), pg.dedupe_key, pg.state,
           pg.first_seen_at, pg.last_seen_at, pg.occurrence_count, pg.notified_level,
           pg.last_notified_at, pg.acknowledged_at, pg.acknowledged_by, pg.resolved_at, pg.resolved_by
      from (
        select u.*
          from (
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is null
        order by (case when a.state = 'resolved' then 1 else 0 end), (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) > v_after_flag
        order by (case when a.state = 'resolved' then 1 else 0 end), (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) = v_after_flag
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end > p_after_rank
        order by (case when a.state = 'resolved' then 1 else 0 end), (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) = v_after_flag
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at < p_after_last_seen_at
        order by (case when a.state = 'resolved' then 1 else 0 end), (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) = v_after_flag
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at = p_after_last_seen_at
          and a.id > p_after_id
        order by (case when a.state = 'resolved' then 1 else 0 end), (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end), a.last_seen_at desc, a.id
        limit v_limit)
          ) u
         order by (u.state = 'resolved'), u.rank, u.last_seen_at desc, u.id
         limit v_limit
      ) pg
     order by (pg.state = 'resolved'), pg.rank, pg.last_seen_at desc, pg.id;

    else
    return query
    select pg.id, pg.code, pg.severity, pg.tenant_id,
           (select t.name from public.tenants t where t.id = pg.tenant_id), pg.dedupe_key, pg.state,
           pg.first_seen_at, pg.last_seen_at, pg.occurrence_count, pg.notified_level,
           pg.last_notified_at, pg.acknowledged_at, pg.acknowledged_by, pg.resolved_at, pg.resolved_by
      from (
        select u.*
          from (
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is null
        order by (case when a.state = 'resolved' then 1 else 0 end) desc, (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) < v_after_flag
        order by (case when a.state = 'resolved' then 1 else 0 end) desc, (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) = v_after_flag
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end < p_after_rank
        order by (case when a.state = 'resolved' then 1 else 0 end) desc, (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) = v_after_flag
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at > p_after_last_seen_at
        order by (case when a.state = 'resolved' then 1 else 0 end) desc, (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
      union all
      (select a.id, a.code, a.severity, a.tenant_id, a.dedupe_key, a.state, a.first_seen_at, a.last_seen_at,
              a.occurrence_count, a.notified_level, a.last_notified_at, a.acknowledged_at,
              a.acknowledged_by, a.resolved_at, a.resolved_by,
              case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end as rank
         from public.operational_alerts a
        where (case when a.state = 'resolved' then 1 else 0 end) between v_min_flag and v_max_flag
          and p_after_id is not null
          and (case when a.state = 'resolved' then 1 else 0 end) = v_after_flag
          and case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end = p_after_rank
          and a.last_seen_at = p_after_last_seen_at
          and a.id < p_after_id
        order by (case when a.state = 'resolved' then 1 else 0 end) desc, (case a.severity when 'critical' then 1 when 'warning' then 2 when 'info' then 3 else 99 end) desc, a.last_seen_at asc, a.id desc
        limit v_limit)
          ) u
         order by (u.state = 'resolved') desc, u.rank desc, u.last_seen_at asc, u.id desc
         limit v_limit
      ) pg
     order by (pg.state = 'resolved') desc, pg.rank desc, pg.last_seen_at asc, pg.id desc;

    end if;
  end if;
end;
$$;

-- ---------------------------------------------------------------------------
-- 4. Ownership and EXECUTE grants (the 0021 / 0052 contract: provisioner-owned, one caller role)
-- ---------------------------------------------------------------------------
-- ALTER FUNCTION ... OWNER needs CREATE on the schema for the new owner. Grant it only when the role
-- lacks it, and revoke only what this block granted, so a pre-existing privilege is never removed.
do $$
declare
  v_granted boolean := false;
begin
  if not has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE') then
    grant create on schema app to saas_platform_provisioner;
    v_granted := true;
  end if;
  alter function app.platform_list_tenants(text, timestamptz, text, uuid, boolean, integer)
    owner to saas_platform_provisioner;
  alter function app.platform_list_operational_alerts(text, boolean, integer, timestamptz, uuid, boolean, integer)
    owner to saas_platform_provisioner;
  if v_granted then
    revoke create on schema app from saas_platform_provisioner;
  end if;
end
$$;

do $$
declare
  fn text;
  r text;
begin
  foreach fn in array array[
    'app.platform_list_tenants(text, timestamptz, text, uuid, boolean, integer)',
    'app.platform_list_operational_alerts(text, boolean, integer, timestamptz, uuid, boolean, integer)']
  loop
    execute format('revoke all on function %s from public', fn);
    foreach r in array array['anon', 'authenticated', 'service_role', 'app_backend']
    loop
      if exists (select 1 from pg_catalog.pg_roles where rolname = r) then
        execute format('revoke all on function %s from %I', fn, r);
      end if;
    end loop;
  end loop;
end
$$;

grant execute on function app.platform_list_tenants(text, timestamptz, text, uuid, boolean, integer)
  to saas_platform_admin;
grant execute on function app.platform_list_operational_alerts(text, boolean, integer, timestamptz, uuid, boolean, integer)
  to saas_platform_admin;
