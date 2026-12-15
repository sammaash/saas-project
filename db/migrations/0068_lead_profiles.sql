-- ============================================================================
-- 0068 -- Lead profiles: facts with quotes, rules score, temperature and stage per customer (T1036)
-- ============================================================================
-- Not applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT (the inbox panel keeps its old
-- text, no sort/filter/column is shown, the worker job does nothing) and detects the table when it
-- appears. The whole feature is also off until LEAD_QUALIFICATION_ENABLED is set (default off).
--
--   public.lead_profiles   one row per (tenant, customer), written only by the worker job
--                          (saas/lead_qualification.py) and by a staff stage override:
--     stage          new | engaged | quoted | won | lost, set from existing records only
--     stage_manual   true when staff chose the stage; the worker then keeps it (except STOP)
--     score          0..100, deterministic rules (docs/LEAD_QUALIFICATION.md), rules_version says which
--     temperature    hot (>= 60) | warm (30..59) | cold (< 30)
--     facts          jsonb object: need / quantity_or_budget / needed_by / location, each
--                    {"value": ..., "quote": ..., "message_id": ...}. A fact exists only with a quote
--                    that the server found inside that customer message.
--     reasons        jsonb array of plain-text lines, e.g. "needed_by in 2 days (+20)"
--     extracted_at   when the AI last read this customer's messages (the 10-minute debounce)
--
-- Security model (the 0064 / 0065 / 0066 pattern): RLS enabled AND forced; one app_backend policy
-- keyed on app.current_tenant_id(); a composite FK (customer_id, tenant_id) makes a cross-tenant
-- row impossible even if a bug passed a foreign id; the Supabase default grants are revoked;
-- app_backend holds select, insert and update only (no DELETE: a profile leaves with its
-- customer through the FK cascade).
--
-- Also here (additive, nothing is dropped or deleted):
--   * public.tenant_usage_events.metric accepts a new kind, 'lead_extractions' (one row per AI
--     extraction call). It is NOT one of the three metered limits, so it never counts against the
--     AI-reply allowance. The check constraint is widened in place (every existing row still
--     satisfies it).
--   * public.plans: the new gated feature "lead_qualification" is added to the Growth and Business
--     rows (matched by code; only the features array of limits changes, so any limit a platform
--     admin tuned is kept). Starter is untouched and shows the "Available on Growth" lock.
--
-- Pre-check: 0066 must be applied (plans and tenant_usage_events); this migration fails closed
-- without it. It writes no customer row and backfills nothing: scores appear as the worker runs.
--
-- ROLLBACK NOTE: while LEAD_QUALIFICATION_ENABLED is off (or the table is absent) the application
-- ignores all of this. To remove it, as a NEW forward migration (never by editing this file):
--     drop table public.lead_profiles;
--     update public.plans set limits = jsonb_set(limits, '{features}',
--         coalesce((select jsonb_agg(f order by f) from jsonb_array_elements_text(limits->'features') f
--                    where f <> 'lead_qualification'), '[]'::jsonb))
--      where code in ('growth', 'business');
--     -- only if no 'lead_extractions' usage row was written (select count(*) from
--     -- public.tenant_usage_events where metric = 'lead_extractions' must be 0):
--     alter table public.tenant_usage_events drop constraint tenant_usage_events_metric_check;
--     alter table public.tenant_usage_events add constraint tenant_usage_events_metric_check
--       check (metric in ('ai_replies', 'broadcast_recipients', 'bookings'));
-- (Leaving the widened constraint in place is harmless.)
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.plans') is null
     or pg_catalog.to_regclass('public.tenant_usage_events') is null
     or pg_catalog.to_regclass('public.customers') is null then
    raise exception using errcode = '55000',
      message = '0068 pre-check: migrations 0066 (plans, usage events) and the customers table must be applied first';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. The table
-- ---------------------------------------------------------------------------
create table public.lead_profiles (
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  customer_id   uuid        not null,
  stage         text        not null default 'new',
  stage_manual  boolean     not null default false,
  score         smallint    not null default 0,
  temperature   text        not null default 'cold',
  facts         jsonb       not null default '{}'::jsonb,
  reasons       jsonb       not null default '[]'::jsonb,
  rules_version integer     not null default 1,
  extracted_at  timestamptz,
  updated_at    timestamptz not null default now(),
  primary key (tenant_id, customer_id),
  constraint lead_profiles_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade,
  constraint lead_profiles_stage_check
    check (stage in ('new', 'engaged', 'quoted', 'won', 'lost')),
  constraint lead_profiles_score_check check (score between 0 and 100),
  constraint lead_profiles_temperature_check check (temperature in ('hot', 'warm', 'cold')),
  constraint lead_profiles_facts_check check (jsonb_typeof(facts) = 'object'),
  constraint lead_profiles_reasons_check check (jsonb_typeof(reasons) = 'array'),
  constraint lead_profiles_rules_version_check check (rules_version >= 1)
);
comment on table public.lead_profiles is
  'Lead qualification per customer: AI-extracted facts (each with a verified quote), a deterministic rules score with its reasons, temperature and stage. Written by the worker and by a staff stage override.';
comment on column public.lead_profiles.facts is
  'Object of need / quantity_or_budget / needed_by / location, each {value, quote, message_id}. A fact is stored only when the quote appears in that customer message.';
comment on column public.lead_profiles.stage_manual is
  'True when staff set the stage by hand; the worker keeps it (a STOP still forces lost).';

-- Inbox filter + "Hot first" sort and the customers column read by tenant + temperature/score.
create index lead_profiles_temperature_idx
  on public.lead_profiles (tenant_id, temperature, score desc);

-- ---------------------------------------------------------------------------
-- 2. RLS + grants (the 0064 pattern)
-- ---------------------------------------------------------------------------
alter table public.lead_profiles enable row level security;
alter table public.lead_profiles force row level security;
create policy lead_profiles_backend_all on public.lead_profiles
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
revoke all on public.lead_profiles from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.lead_profiles from service_role;
  end if;
end
$$;
grant select, insert, update on public.lead_profiles to app_backend;

-- ---------------------------------------------------------------------------
-- 3. Usage kind for the AI extraction calls (not one of the metered limits)
-- ---------------------------------------------------------------------------
alter table public.tenant_usage_events drop constraint tenant_usage_events_metric_check;
alter table public.tenant_usage_events add constraint tenant_usage_events_metric_check
  check (metric in ('ai_replies', 'broadcast_recipients', 'bookings', 'lead_extractions'));

-- ---------------------------------------------------------------------------
-- 4. Plans: lead_qualification on Growth and Business (features array only)
-- ---------------------------------------------------------------------------
do $plans$
declare
  v_expected bigint;
  v_rows     bigint;
begin
  select count(*) into v_expected from public.plans where code in ('growth', 'business');
  update public.plans p
     set limits = jsonb_set(
           p.limits, '{features}',
           (select coalesce(jsonb_agg(f order by f), '[]'::jsonb)
              from (select distinct f
                      from (select jsonb_array_elements_text(coalesce(p.limits -> 'features', '[]'::jsonb)) as f
                            union all select 'lead_qualification') u) d))
   where p.code in ('growth', 'business');
  get diagnostics v_rows = row_count;
  -- 0066 upserts both rows, so exactly two exist; anything else means the plan data is not as expected.
  if v_rows <> v_expected or v_rows <> 2 then
    raise exception using errcode = '23514', message = pg_catalog.format(
      '0068 plans: expected rows: 2 (growth and business), found %s and updated %s', v_expected, v_rows);
  end if;
end
$plans$;
