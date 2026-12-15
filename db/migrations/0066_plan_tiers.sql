-- ============================================================================
-- 0066 -- Plan tiers: plan definitions, usage counters, founding marker (T1032)
-- ============================================================================
-- Not applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT (PLAN_ENFORCEMENT off,
-- counters disabled) and detects the objects below when they appear.
--
-- Additive only:
--   * public.tenant_usage_events   one row per metered event (AI reply, broadcast recipient,
--                                  booking). UNIQUE (tenant_id, metric, event_key) makes a retry
--                                  or a duplicate webhook count once. Tenant RLS (forced);
--                                  app_backend can select and insert only (no update/delete).
--   * public.subscriptions         three new columns marking a "founding" tenant (display only):
--                                  founding, founding_discount_percent, founding_until.
--   * public.plans                 Starter / Growth / Business rows (upsert by code) with the
--                                  versioned limits shape validated in saas/plans.py.
--   * backfill                     every tenant WITHOUT a live subscription gets an active Growth
--                                  subscription marked founding (30% off for 12 months, display
--                                  only; billing stays manual). Tenants that already have a
--                                  subscription are not touched.
-- Nothing is dropped, truncated or deleted; no existing row of any existing table is changed
-- except the plan rows named above (matched by code) when they already exist.
--
-- ROLLBACK NOTE: the application ignores all of this while PLAN_ENFORCEMENT is off. To remove
-- it, as a NEW forward migration (never by editing this file): drop table
-- public.tenant_usage_events; alter table public.subscriptions drop column founding, ...
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.subscriptions') is null
     or pg_catalog.to_regclass('public.plans') is null then
    raise exception using errcode = '55000',
      message = '0066 pre-check: migrations 0007 and 0008 must be applied first';
  end if;
  -- The backfill reads and writes every tenant's subscription; RLS is forced on it.
  if not exists (select 1 from pg_catalog.pg_roles
                  where rolname = current_user and (rolsuper or rolbypassrls)) then
    raise exception using errcode = '42501',
      message = '0066 pre-check: the migration role must bypass RLS so the backfill sees every row';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Founding marker (display only)
-- ---------------------------------------------------------------------------
alter table public.subscriptions
  add column if not exists founding boolean not null default false,
  add column if not exists founding_discount_percent smallint,
  add column if not exists founding_until date;
alter table public.subscriptions
  add constraint subscriptions_founding_check
    check (founding_discount_percent is null or founding_discount_percent between 0 and 100);

-- ---------------------------------------------------------------------------
-- 2. Plans (platform-owned). Upsert by code; deterministic ids for fresh databases.
-- ---------------------------------------------------------------------------
insert into public.plans (id, code, name, description, monthly_price, currency, is_active, limits)
values
  ('d0000000-0000-4000-8000-000000000001', 'starter', 'Starter', 'For a business getting started on WhatsApp.', 2900.00, 'KES', true, '{"extra_replies_kes_per_1000":600,"features":[],"limits":{"ai_replies_per_month":1000,"booking_specialists":3,"bookings_per_month":150,"broadcast_recipients_per_month":0,"catalogue_products":50,"seats":2},"version":1}'::jsonb),
  ('d0000000-0000-4000-8000-000000000002', 'growth', 'Growth', 'Quotations, templates, broadcasts and automations.', 7500.00, 'KES', true, '{"extra_replies_kes_per_1000":500,"features":["automations","booking_advanced","bot_quality","broadcasts","message_templates","quotations"],"limits":{"ai_replies_per_month":5000,"booking_specialists":5,"bookings_per_month":null,"broadcast_recipients_per_month":2000,"catalogue_products":500,"seats":5},"version":1}'::jsonb),
  ('d0000000-0000-4000-8000-000000000003', 'business', 'Business', 'Everything in Growth with the highest limits and bot quality comparison.', 18000.00, 'KES', true, '{"extra_replies_kes_per_1000":400,"features":["automations","booking_advanced","bot_quality","bot_quality_compare","broadcasts","message_templates","quotations"],"limits":{"ai_replies_per_month":15000,"booking_specialists":15,"bookings_per_month":null,"broadcast_recipients_per_month":10000,"catalogue_products":null,"seats":15},"version":1}'::jsonb)
on conflict (code) do update
  set name = excluded.name, description = excluded.description,
      monthly_price = excluded.monthly_price, currency = excluded.currency,
      is_active = true, limits = excluded.limits;

-- ---------------------------------------------------------------------------
-- 3. Usage events
-- ---------------------------------------------------------------------------
create table public.tenant_usage_events (
  -- uuid, not an identity column: an identity sequence would receive the Data API roles' default
  -- privileges (the 0041 leak), and no other tenant table here owns a sequence.
  id          uuid        primary key default gen_random_uuid(),
  tenant_id   uuid        not null references public.tenants (id) on delete cascade,
  metric      text        not null,
  period      text        not null,
  event_key   text        not null,
  qty         integer     not null default 1,
  occurred_at timestamptz not null default now(),
  constraint tenant_usage_events_metric_check
    check (metric in ('ai_replies', 'broadcast_recipients', 'bookings')),
  constraint tenant_usage_events_period_check
    check (period ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
  constraint tenant_usage_events_key_check
    check (char_length(event_key) between 1 and 200),
  constraint tenant_usage_events_qty_check check (qty > 0),
  -- Exactly-once: a retry or a duplicate webhook carries the same key and is ignored.
  constraint tenant_usage_events_once unique (tenant_id, metric, event_key)
);
create index tenant_usage_events_period_idx
  on public.tenant_usage_events (tenant_id, metric, period);
comment on table public.tenant_usage_events is
  'One row per metered event (counted exactly once per event_key). period = YYYY-MM in the '
  'tenant timezone at the time of the event. Counters only: no message text or customer data.';

alter table public.tenant_usage_events enable row level security;
alter table public.tenant_usage_events force row level security;
create policy tenant_usage_events_backend_select on public.tenant_usage_events
  for select to app_backend using (tenant_id = app.current_tenant_id());
create policy tenant_usage_events_backend_insert on public.tenant_usage_events
  for insert to app_backend with check (tenant_id = app.current_tenant_id());
revoke all on public.tenant_usage_events from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.tenant_usage_events from service_role;
  end if;
end
$$;
grant select, insert on public.tenant_usage_events to app_backend;

-- ---------------------------------------------------------------------------
-- 4. Backfill: tenants without a live subscription go on Growth (founding). Asserted.
-- ---------------------------------------------------------------------------
do $backfill$
declare
  v_growth   uuid;
  v_expected bigint;
  v_rows     bigint;
begin
  select id into v_growth from public.plans where code = 'growth';
  select count(*) into v_expected
    from public.tenants t
   where not exists (select 1 from public.subscriptions s
                      where s.tenant_id = t.id
                        and s.status in ('trial', 'active', 'past_due', 'suspended'));
  insert into public.subscriptions
         (tenant_id, plan_id, status, billing_method, current_period_start, current_period_end,
          founding, founding_discount_percent, founding_until)
  select t.id, v_growth, 'active', 'manual', date_trunc('month', now())::date,
         (date_trunc('month', now()) + interval '1 month - 1 day')::date,
         true, 30, (now() + interval '12 months')::date
    from public.tenants t
   where not exists (select 1 from public.subscriptions s
                      where s.tenant_id = t.id
                        and s.status in ('trial', 'active', 'past_due', 'suspended'));
  get diagnostics v_rows = row_count;
  if v_rows <> v_expected then
    raise exception using errcode = '23514', message = pg_catalog.format(
      '0066 backfill: expected rows: 1 per tenant without a live subscription (%s), got %s',
      v_expected, v_rows);
  end if;
end
$backfill$;
