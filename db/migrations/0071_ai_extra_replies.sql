-- ============================================================================
-- 0071 -- Extra AI replies granted by a Samma admin for one month (T1048)
-- ============================================================================
-- Not applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT (extras read as 0, the admin form
-- says "not available yet") and detects the table when it appears. While it is absent the AI is
-- never paused (fail open, see saas/usage.py ai_paused).
--
-- Additive only: ONE new table; no existing table, column, row or grant is changed.
--   * public.tenant_usage_extras   one row per grant of extra AI replies for a tenant and month.
--                                  Amounts add up. Tenant RLS (forced); app_backend can select and
--                                  insert only (no update/delete), exactly like 0066's usage table.
-- Billing stays manual: nothing here charges anyone.
--
-- ROLLBACK NOTE: the application ignores the table while it is missing. To remove it, as a NEW
-- forward migration (never by editing this file): drop table public.tenant_usage_extras;
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.tenant_usage_events') is null then
    raise exception using errcode = '55000',
      message = '0071 pre-check: migration 0066 (tenant_usage_events) must be applied first';
  end if;
end
$$;

create table public.tenant_usage_extras (
  -- uuid, not an identity column (same reasoning as 0066: no sequence for the Data API roles).
  id          uuid        primary key default gen_random_uuid(),
  tenant_id   uuid        not null references public.tenants (id) on delete cascade,
  metric      text        not null default 'ai_replies',
  period      text        not null,
  amount      integer     not null,
  reason      text        not null,
  created_by  text,
  created_at  timestamptz not null default now(),
  constraint tenant_usage_extras_metric_check check (metric in ('ai_replies')),
  constraint tenant_usage_extras_period_check
    check (period ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
  constraint tenant_usage_extras_amount_check check (amount > 0),
  constraint tenant_usage_extras_reason_check check (char_length(btrim(reason)) between 1 and 500)
);
create index tenant_usage_extras_period_idx
  on public.tenant_usage_extras (tenant_id, metric, period);
comment on table public.tenant_usage_extras is
  'Extra AI replies a Samma admin granted a tenant for one YYYY-MM period (tenant timezone). '
  'Additive: the grants of a period are summed. No customer data.';

alter table public.tenant_usage_extras enable row level security;
alter table public.tenant_usage_extras force row level security;
create policy tenant_usage_extras_backend_select on public.tenant_usage_extras
  for select to app_backend using (tenant_id = app.current_tenant_id());
create policy tenant_usage_extras_backend_insert on public.tenant_usage_extras
  for insert to app_backend with check (tenant_id = app.current_tenant_id());
revoke all on public.tenant_usage_extras from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.tenant_usage_extras from service_role;
  end if;
end
$$;
grant select, insert on public.tenant_usage_extras to app_backend;
