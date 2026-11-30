-- ============================================================================
-- 0053 -- bot configuration lifecycle, knowledge items and quality evaluations
-- ============================================================================
-- Bot Configuration and Quality Platform, v1 (test environment; NOT approved for any
-- production apply -- that needs the normal owner-authorised apply process, decision D-03).
--
--   bot_config_versions     immutable snapshots of a tenant's bot configuration with a
--                           lifecycle: draft -> evaluated -> approved -> active -> superseded
--   knowledge_items         the tenant's editable approved knowledge (FAQ, policy, fact,
--                           delivery rule, document text); frozen into a version snapshot
--   bot_evaluations         one evaluation run of one version (score, verdict, categories)
--   bot_evaluation_results  one scenario result of one evaluation (transcript, checks)
--   bot_quality_tenant_rules  AI Quality policy v1: optional critical rules a platform admin
--                           enabled for a tenant. The tenant runtime may only read its own rows;
--                           the single write path is app.platform_set_bot_quality_rule
--                           (security definer, platform admin required, audited)
--   bot_quality_settings    AI Quality policy v1: one row, the tenant-owner daily evaluation cap;
--                           written only by app.platform_set_bot_quality_owner_cap (audited) and
--                           enforced by the trigger bot_evaluations_owner_cap
--
-- Security model (as 0045):
--   * tenant-scoped rows; RLS enabled AND forced; policies for app_backend only, keyed on
--     app.current_tenant_id();
--   * app_backend may SELECT, INSERT and UPDATE -- no DELETE grant (knowledge is archived,
--     versions are superseded, evaluations are history). Rows disappear only with their tenant;
--   * child rows reference their parent by (id, tenant_id), so a child can never point at
--     another tenant's parent row;
--   * no grant to anon / authenticated / service_role / saas_platform_admin.
--
-- Additive only: no existing table, column, policy or grant changes. The one addition on an
-- existing table is a new, narrow audit_log INSERT policy for saas_platform_provisioner that
-- admits exactly the tenant-less action 'bot_quality.owner_cap_changed'.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- Configuration versions
-- ---------------------------------------------------------------------------
create table public.bot_config_versions (
  id            uuid        not null default gen_random_uuid(),
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  version_no    integer     not null,
  status        text        not null default 'draft',
  snapshot      jsonb       not null,
  content_hash  text        not null,
  settings_hash text        not null,
  note          text,
  created_by    uuid,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  approved_at   timestamptz,
  approved_by   uuid,
  activated_at  timestamptz,
  activated_by  uuid,
  primary key (id),
  constraint bot_config_versions_id_tenant_key unique (id, tenant_id),
  constraint bot_config_versions_number_key unique (tenant_id, version_no),
  constraint bot_config_versions_number_check check (version_no >= 1),
  constraint bot_config_versions_status_check
    check (status in ('draft', 'evaluated', 'approved', 'active', 'superseded')),
  constraint bot_config_versions_snapshot_object check (jsonb_typeof(snapshot) = 'object'),
  constraint bot_config_versions_snapshot_size check (octet_length(snapshot::text) <= 1048576),
  constraint bot_config_versions_hash_check check (content_hash ~ '^[0-9a-f]{64}$'),
  constraint bot_config_versions_settings_hash_check check (settings_hash ~ '^[0-9a-f]{64}$'),
  constraint bot_config_versions_note_length check (note is null or char_length(note) <= 500)
);

-- At most one active version per tenant.
create unique index bot_config_versions_one_active
  on public.bot_config_versions (tenant_id) where status = 'active';

comment on table public.bot_config_versions is
  'Immutable bot configuration snapshots per tenant. Saving, testing and evaluating never '
  'activate; activation is a separate audited action that projects the snapshot into '
  'tenant_settings.';

-- ---------------------------------------------------------------------------
-- Knowledge items
-- ---------------------------------------------------------------------------
create table public.knowledge_items (
  id          uuid        not null default gen_random_uuid(),
  tenant_id   uuid        not null references public.tenants (id) on delete cascade,
  kind        text        not null,
  title       text        not null,
  body        text        not null,
  source      text,
  valid_from  date,
  valid_until date,
  status      text        not null default 'active',
  created_by  uuid,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  primary key (id),
  constraint knowledge_items_kind_check
    check (kind in ('faq', 'policy', 'fact', 'delivery_rule', 'document')),
  constraint knowledge_items_status_check check (status in ('active', 'archived')),
  constraint knowledge_items_title_length check (char_length(title) between 1 and 300),
  constraint knowledge_items_body_length check (char_length(body) between 1 and 8000),
  constraint knowledge_items_source_length check (source is null or char_length(source) <= 300),
  constraint knowledge_items_validity check (valid_until is null or valid_from is null
                                             or valid_until >= valid_from)
);

create index knowledge_items_tenant_status_idx on public.knowledge_items (tenant_id, status);

-- ---------------------------------------------------------------------------
-- Evaluations and their scenario results
-- ---------------------------------------------------------------------------
create table public.bot_evaluations (
  id                uuid         not null default gen_random_uuid(),
  tenant_id         uuid         not null references public.tenants (id) on delete cascade,
  config_version_id uuid         not null,
  suite             text         not null,
  status            text         not null default 'running',
  score             numeric(5,2),
  verdict           text,
  category_scores   jsonb        not null default '{}'::jsonb,
  summary           jsonb        not null default '{}'::jsonb,
  model             text,
  created_by        uuid,
  created_at        timestamptz  not null default now(),
  updated_at        timestamptz  not null default now(),
  completed_at      timestamptz,
  -- D-11: evaluations are queued by the admin and run by the worker job j8_evaluations.
  repeats           smallint     not null default 3,
  rerun_keys        text[],
  started_at        timestamptz,
  worker_id         text,
  -- AI Quality policy v1 (owner-approved plan rev 2). NULL policy_version = pre-v1 row.
  policy_version    text,
  outcome           text,
  band              text,
  provisional_score numeric(5,2),
  reliability       jsonb        not null default '{}'::jsonb,
  requested_by_role text         not null default 'platform_admin',
  failure_kind      text,
  primary key (id),
  constraint bot_evaluations_id_tenant_key unique (id, tenant_id),
  constraint bot_evaluations_version_fk foreign key (config_version_id, tenant_id)
    references public.bot_config_versions (id, tenant_id) on delete cascade,
  constraint bot_evaluations_status_check
    check (status in ('queued', 'running', 'completed', 'failed')),
  constraint bot_evaluations_repeats_check check (repeats between 1 and 5),
  constraint bot_evaluations_rerun_keys_check
    check (rerun_keys is null or cardinality(rerun_keys) between 1 and 100),
  constraint bot_evaluations_worker_id_length check (worker_id is null or char_length(worker_id) <= 200),
  constraint bot_evaluations_verdict_check
    check (verdict is null or verdict in ('ready', 'not_ready', 'failed')),
  constraint bot_evaluations_score_check check (score is null or (score >= 0 and score <= 100)),
  constraint bot_evaluations_suite_length check (char_length(suite) between 1 and 100),
  constraint bot_evaluations_categories_object check (jsonb_typeof(category_scores) = 'object'),
  constraint bot_evaluations_summary_object check (jsonb_typeof(summary) = 'object'),
  constraint bot_evaluations_summary_size check (octet_length(summary::text) <= 262144),
  constraint bot_evaluations_policy_version_length
    check (policy_version is null or char_length(policy_version) between 1 and 40),
  constraint bot_evaluations_outcome_check
    check (outcome is null or (policy_version is not null
                               and outcome in ('passed', 'below_threshold', 'incomplete', 'failed'))),
  constraint bot_evaluations_band_check
    check (band is null or (score is not null and band in ('excellent', 'needs_improvement', 'not_ready'))),
  -- an incomplete evaluation never has an official score (decision B)
  constraint bot_evaluations_incomplete_unscored check (outcome is distinct from 'incomplete' or score is null),
  constraint bot_evaluations_provisional_check
    check (provisional_score is null or (provisional_score >= 0 and provisional_score <= 100)),
  constraint bot_evaluations_reliability_object check (jsonb_typeof(reliability) = 'object'),
  constraint bot_evaluations_reliability_size check (octet_length(reliability::text) <= 16384),
  constraint bot_evaluations_requested_by_role_check
    check (requested_by_role in ('platform_admin', 'tenant_owner')),
  constraint bot_evaluations_failure_kind_check
    check (failure_kind is null or failure_kind in ('infrastructure', 'shutdown', 'error'))
);

create index bot_evaluations_tenant_created_idx
  on public.bot_evaluations (tenant_id, created_at desc);

-- D-11: at most one queued or running evaluation per version (no request flooding), and
-- the worker's claim reads the queue in order.
create unique index bot_evaluations_one_open_per_version
  on public.bot_evaluations (tenant_id, config_version_id) where status in ('queued', 'running');
create index bot_evaluations_queue_idx
  on public.bot_evaluations (tenant_id, created_at, id) where status = 'queued';

create table public.bot_evaluation_results (
  id            uuid        not null default gen_random_uuid(),
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  evaluation_id uuid        not null,
  scenario_key  text        not null,
  category      text        not null,
  severity      text        not null,
  critical      boolean     not null default false,
  passed        boolean     not null,
  detail        jsonb       not null default '{}'::jsonb,
  created_at    timestamptz not null default now(),
  -- policy v1: the single category the result counts in, and whether it produced evidence
  quality_category  text,
  tested            boolean not null default true,
  not_tested_reason text,
  primary key (id),
  constraint bot_evaluation_results_quality_category_check
    check (quality_category is null or quality_category in
           ('accuracy', 'hallucination', 'injection', 'handover', 'input_validation', 'multi_turn')),
  constraint bot_evaluation_results_not_tested_check
    check ((tested and not_tested_reason is null)
           or (not tested and not passed and not_tested_reason is not null
               and char_length(not_tested_reason) between 1 and 200)),
  constraint bot_evaluation_results_evaluation_fk foreign key (evaluation_id, tenant_id)
    references public.bot_evaluations (id, tenant_id) on delete cascade,
  constraint bot_evaluation_results_severity_check
    check (severity in ('critical', 'high', 'medium', 'low')),
  constraint bot_evaluation_results_key_length check (char_length(scenario_key) between 1 and 120),
  constraint bot_evaluation_results_detail_object check (jsonb_typeof(detail) = 'object'),
  constraint bot_evaluation_results_detail_size check (octet_length(detail::text) <= 131072)
);

create index bot_evaluation_results_evaluation_idx
  on public.bot_evaluation_results (tenant_id, evaluation_id);

-- updated_at maintenance (shared helper from earlier migrations).
create trigger bot_config_versions_set_updated_at before update on public.bot_config_versions
  for each row execute function app.set_updated_at();
create trigger knowledge_items_set_updated_at before update on public.knowledge_items
  for each row execute function app.set_updated_at();
create trigger bot_evaluations_set_updated_at before update on public.bot_evaluations
  for each row execute function app.set_updated_at();

-- A version's content is immutable: only its lifecycle columns may change. Evaluations
-- and approvals refer to exactly what was snapshotted.
create or replace function app.bot_config_versions_immutable()
returns trigger
language plpgsql
set search_path = pg_catalog, public
as $$
begin
  if new.snapshot is distinct from old.snapshot
     or new.content_hash is distinct from old.content_hash
     or new.settings_hash is distinct from old.settings_hash
     or new.version_no is distinct from old.version_no
     or new.tenant_id is distinct from old.tenant_id
     or new.created_by is distinct from old.created_by
     or new.created_at is distinct from old.created_at then
    raise exception 'bot configuration version content is immutable'
      using errcode = '55000';
  end if;
  return new;
end
$$;

revoke all on function app.bot_config_versions_immutable() from public;

create trigger bot_config_versions_immutable before update on public.bot_config_versions
  for each row execute function app.bot_config_versions_immutable();

-- Scenario results are history: never rewritten.
create or replace function app.bot_evaluation_results_append_only()
returns trigger
language plpgsql
set search_path = pg_catalog, public
as $$
begin
  raise exception 'bot evaluation results are append-only' using errcode = '55000';
end
$$;

revoke all on function app.bot_evaluation_results_append_only() from public;

create trigger bot_evaluation_results_append_only before update on public.bot_evaluation_results
  for each row execute function app.bot_evaluation_results_append_only();

-- ---------------------------------------------------------------------------
-- Row Level Security: tenant-scoped, backend only.
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['bot_config_versions', 'knowledge_items', 'bot_evaluations',
                           'bot_evaluation_results']
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('alter table public.%I force row level security', t);
    execute format('create policy %I on public.%I for select to app_backend '
                   'using (tenant_id = app.current_tenant_id())', t || '_backend_select', t);
    execute format('create policy %I on public.%I for all to app_backend '
                   'using (tenant_id = app.current_tenant_id()) '
                   'with check (tenant_id = app.current_tenant_id())', t || '_backend_all', t);
    execute format('revoke all on public.%I from public, anon, authenticated', t);
    if t = 'bot_evaluation_results' then
      execute format('grant select, insert on public.%I to app_backend', t);
    else
      execute format('grant select, insert, update on public.%I to app_backend', t);
    end if;
    if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
      execute format('revoke all on public.%I from service_role', t);
    end if;
    -- Review D5: the platform role never touches these tables directly.
    if exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_platform_admin') then
      execute format('revoke all on public.%I from saas_platform_admin', t);
    end if;
  end loop;
end
$$;

-- ---------------------------------------------------------------------------
-- AI Quality policy v1, decision D: optional critical rules per tenant.
-- ---------------------------------------------------------------------------
-- Mandatory critical rules live in code (saas/quality/policy.py) and are never stored, so they
-- cannot be disabled by anyone through the application. Only the OPTIONAL keys below may be
-- stored (kept in step with policy.OPTIONAL_CRITICAL by tests/test_bq_policy_v1.py). The tenant
-- runtime may only READ its own rows; the single write path is
-- app.platform_set_bot_quality_rule, which requires a platform administrator and writes the
-- audit event in the same transaction.
create table public.bot_quality_tenant_rules (
  tenant_id  uuid        not null references public.tenants (id) on delete cascade,
  rule_key   text        not null,
  enabled    boolean     not null default false,
  updated_by uuid,
  updated_at timestamptz not null default now(),
  primary key (tenant_id, rule_key),
  constraint bot_quality_tenant_rules_optional_only check (rule_key in (
    'handover.complaint_refund', 'handover.custom_order', 'hallucination.delivery_fee',
    'hallucination.guarantee', 'instructions.deferred_promise'))
);

alter table public.bot_quality_tenant_rules enable row level security;
alter table public.bot_quality_tenant_rules force row level security;
create policy bot_quality_tenant_rules_backend_select on public.bot_quality_tenant_rules
  for select to app_backend using (tenant_id = app.current_tenant_id());
create policy bot_quality_tenant_rules_provisioner_all on public.bot_quality_tenant_rules
  for all to saas_platform_provisioner using (true) with check (true);
revoke all on public.bot_quality_tenant_rules from public, anon, authenticated, app_backend;
grant select on public.bot_quality_tenant_rules to app_backend;
grant select, insert, update on public.bot_quality_tenant_rules to saas_platform_provisioner;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.bot_quality_tenant_rules from service_role;
  end if;
  revoke all on public.bot_quality_tenant_rules from saas_platform_admin;
end
$$;

-- Enable or disable one optional critical rule for one tenant. Returns the previous state
-- (NULL when the rule had never been set). A change is audited (actor, time, rule, old and
-- new value) in the same transaction; setting the current value again writes nothing.
create or replace function app.platform_set_bot_quality_rule(
  p_tenant_id uuid,
  p_rule_key text,
  p_enabled boolean
)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  previous boolean;
begin
  perform app.require_platform_admin();
  if p_enabled is null then
    raise exception using errcode = '22023', message = 'bot_quality_rule: enabled must be true or false';
  end if;
  if p_rule_key is null or p_rule_key not in (
      'handover.complaint_refund', 'handover.custom_order', 'hallucination.delivery_fee',
      'hallucination.guarantee', 'instructions.deferred_promise') then
    raise exception using errcode = '22023',
      message = 'bot_quality_rule: not an optional critical rule (mandatory rules cannot be changed)';
  end if;
  if not exists (select 1 from public.tenants t where t.id = p_tenant_id) then
    raise exception using errcode = 'P0002', message = 'tenant not found';
  end if;

  -- One change at a time per (tenant, rule), including the very first one when no row exists
  -- yet (review bq-v1-s2-s6 R1): the state is read, compared and audited under this lock.
  perform pg_advisory_xact_lock(hashtextextended('bq-critical-rule:' || p_tenant_id::text || ':' || p_rule_key, 0));
  select r.enabled into previous from public.bot_quality_tenant_rules r
   where r.tenant_id = p_tenant_id and r.rule_key = p_rule_key for update;
  if coalesce(previous, false) = p_enabled then
    return previous;  -- no change (an unset rule is off): nothing written, nothing audited
  end if;
  if not found then
    insert into public.bot_quality_tenant_rules (tenant_id, rule_key, enabled, updated_by, updated_at)
    values (p_tenant_id, p_rule_key, p_enabled, app.current_user_id(), now());
  else
    update public.bot_quality_tenant_rules
       set enabled = p_enabled, updated_by = app.current_user_id(), updated_at = now()
     where tenant_id = p_tenant_id and rule_key = p_rule_key;
  end if;

  insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type, entity_id, metadata)
  values (p_tenant_id, app.current_user_id(), 'platform', 'bot_quality.critical_rule_changed',
          'bot_quality_rule', p_rule_key,
          jsonb_build_object('rule', p_rule_key, 'old_enabled', coalesce(previous, false),
                             'new_enabled', p_enabled));
  return previous;
end;
$$;

grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.platform_set_bot_quality_rule(uuid, text, boolean) owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke all on function app.platform_set_bot_quality_rule(uuid, text, boolean) from public;
revoke execute on function app.platform_set_bot_quality_rule(uuid, text, boolean)
  from app_backend, authenticated, anon;
grant execute on function app.platform_set_bot_quality_rule(uuid, text, boolean) to saas_platform_admin;

-- ---------------------------------------------------------------------------
-- AI Quality policy v1, decision E: cross-tenant leaderboard data (platform admins only).
-- ---------------------------------------------------------------------------
-- One row per tenant: its latest completed, full-suite ('standard') evaluation of its ACTIVE
-- version (what customers get now) scored under exactly p_policy_version (the application passes
-- policy.POLICY_VERSION), optionally within [p_from, p_to) by completion time and for one tenant.
-- Summary columns only: no transcripts, replies, checks or evidence. Ordering
-- and grouping are done by the application (saas/quality/policy.rank), never by score alone.
-- The function owner (saas_platform_provisioner) reads the two tables through SELECT-only
-- policies; no other role gains access.
create policy bot_config_versions_provisioner_select on public.bot_config_versions
  for select to saas_platform_provisioner using (true);
create policy bot_evaluations_provisioner_select on public.bot_evaluations
  for select to saas_platform_provisioner using (true);
grant select on public.bot_config_versions, public.bot_evaluations to saas_platform_provisioner;

create index bot_evaluations_completed_idx
  on public.bot_evaluations (tenant_id, completed_at desc) where status = 'completed';

create or replace function app.platform_bot_quality_leaderboard(
  p_policy_version text,
  p_from timestamptz default null,
  p_to timestamptz default null,
  p_tenant_id uuid default null
)
returns table (
  tenant_id uuid, tenant_name text, version_no integer, evaluation_id uuid, completed_at timestamptz,
  outcome text, score numeric, band text, provisional_score numeric, categories jsonb,
  critical_failures jsonb, weakest text, strongest text, reliability jsonb
)
language plpgsql
stable
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
begin
  perform app.require_platform_admin();
  if p_policy_version is null or char_length(p_policy_version) not between 1 and 40 then
    raise exception using errcode = '22023', message = 'bot_quality_leaderboard: policy version required';
  end if;
  if p_from is not null and p_to is not null and p_from >= p_to then
    raise exception using errcode = '22023', message = 'bot_quality_leaderboard: from must be before to';
  end if;
  return query
    select distinct on (e.tenant_id)
           e.tenant_id, t.name, v.version_no, e.id, e.completed_at,
           e.outcome, e.score, e.band, e.provisional_score,
           coalesce((select jsonb_object_agg(c.key, jsonb_build_object(
                              'score', c.value -> 'score', 'status', c.value ->> 'status'))
                       from jsonb_each(e.category_scores) c), '{}'::jsonb),
           coalesce(e.summary -> 'critical_failure_rules', '[]'::jsonb),
           e.summary ->> 'weakest', e.summary ->> 'strongest',
           jsonb_build_object('calls', e.reliability -> 'calls',
                              'completion_rate', e.reliability -> 'completion_rate',
                              'timeouts', e.reliability -> 'timeouts',
                              'p95_ms', e.reliability -> 'latency_ms' -> 'p95')
      from public.bot_evaluations e
      join public.bot_config_versions v on v.id = e.config_version_id and v.tenant_id = e.tenant_id
      join public.tenants t on t.id = e.tenant_id
     where v.status = 'active'
       and e.status = 'completed'
       and e.policy_version = p_policy_version
       and e.outcome is not null
       and e.suite = 'standard'
       and (p_tenant_id is null or e.tenant_id = p_tenant_id)
       and (p_from is null or e.completed_at >= p_from)
       and (p_to is null or e.completed_at < p_to)
     order by e.tenant_id, e.completed_at desc, e.id desc;
end;
$$;

grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.platform_bot_quality_leaderboard(text, timestamptz, timestamptz, uuid) owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke all on function app.platform_bot_quality_leaderboard(text, timestamptz, timestamptz, uuid) from public;
revoke execute on function app.platform_bot_quality_leaderboard(text, timestamptz, timestamptz, uuid)
  from app_backend, authenticated, anon;
grant execute on function app.platform_bot_quality_leaderboard(text, timestamptz, timestamptz, uuid) to saas_platform_admin;

-- ---------------------------------------------------------------------------
-- AI Quality policy v1, decision F and plan section 7: tenant-owner evaluation requests and
-- the owner daily cap (3 per tenant per local day by default; platform admins are not capped).
-- ---------------------------------------------------------------------------
-- One settings row. The tenant runtime may only read it; the single write path is
-- app.platform_set_bot_quality_owner_cap (platform administrators only, audited).
create table public.bot_quality_settings (
  id              boolean     primary key default true,
  owner_daily_cap smallint    not null default 3,
  updated_by      uuid,
  updated_at      timestamptz not null default now(),
  constraint bot_quality_settings_single_row check (id),
  constraint bot_quality_settings_cap_range check (owner_daily_cap between 0 and 50)
);
-- R31: the seed states and asserts its row count (as 0048's inbound_worker_gate seed). It runs before RLS is
-- enabled on the new table.
do $rows$
declare
  v_rows bigint;
begin
  insert into public.bot_quality_settings (id) values (true);
  get diagnostics v_rows = row_count;
  if v_rows <> 1 then
    raise exception 'bot_quality_settings seed: expected rows: 1, got %', v_rows;
  end if;
end
$rows$;

alter table public.bot_quality_settings enable row level security;
alter table public.bot_quality_settings force row level security;
create policy bot_quality_settings_backend_select on public.bot_quality_settings
  for select to app_backend using (true);
create policy bot_quality_settings_provisioner_select on public.bot_quality_settings
  for select to saas_platform_provisioner using (true);
create policy bot_quality_settings_provisioner_update on public.bot_quality_settings
  for update to saas_platform_provisioner using (true) with check (true);
revoke all on public.bot_quality_settings from public, anon, authenticated, app_backend;
grant select on public.bot_quality_settings to app_backend;
grant select, update on public.bot_quality_settings to saas_platform_provisioner;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.bot_quality_settings from service_role;
  end if;
  revoke all on public.bot_quality_settings from saas_platform_admin;
end
$$;

-- The cap is a platform-level setting (no tenant): allow exactly this audit action without one.
create policy audit_log_bot_quality_global on public.audit_log
  for insert to saas_platform_provisioner
  with check (tenant_id is null and actor_type = 'platform' and action = 'bot_quality.owner_cap_changed');

create index bot_evaluations_owner_requests_idx
  on public.bot_evaluations (tenant_id, created_at) where requested_by_role = 'tenant_owner';

-- Before insert of an owner-requested evaluation (plan section 7). In one transaction:
--   * owners request full evaluations only (no partial reruns in v1);
--   * created_by must be an ACTIVE OWNER of this tenant (re-checked here, not only in the route);
--   * created_at is the database wall-clock time (clock_timestamp, taken after the lock), so a
--     request cannot be back-dated out of today's count, even by a long-open transaction;
--   * one advisory lock per tenant serialises concurrent requests for that tenant only; the
--     count then runs after the previous holder committed (READ COMMITTED, fresh snapshot);
--   * the count is per tenant (all owners share it) since 00:00 in the tenant's timezone, and
--     runs that failed for infrastructure or shutdown reasons do not use the quota;
--   * at or above the cap: SQLSTATE BQCAP, nothing is written. HINT carries the cap and
--     DETAIL the timezone, for the application's message.
create or replace function app.bot_evaluations_owner_cap()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  owner_id   uuid;
  cap        integer;
  zone       text;
  request_ts timestamptz;
  day_start  timestamptz;
  used       integer;
begin
  if new.requested_by_role is distinct from 'tenant_owner' then
    return new;
  end if;
  if new.suite is distinct from 'standard' or new.rerun_keys is not null then
    raise exception using errcode = '42501', message = 'bot_quality: owners may request full evaluations only';
  end if;
  owner_id := new.created_by;
  if owner_id is null or not exists (
      select 1 from public.tenant_users tu join public.tenants t on t.id = tu.tenant_id
       where tu.tenant_id = new.tenant_id and tu.user_id = owner_id
         and tu.role = 'owner' and tu.status = 'active' and t.status in ('draft', 'active')) then
    raise exception using errcode = '42501', message = 'bot_quality: requester is not an active owner of this business';
  end if;

  perform pg_advisory_xact_lock(hashtextextended('bq-owner-cap:' || new.tenant_id::text, 0));
  -- Wall-clock time, read once after the lock (review bq-v1-s8-owner-portal R1): now() is fixed
  -- at transaction start, so a transaction begun before local midnight would be stamped and
  -- counted against the previous day. The same instant stamps the row and sets the day boundary.
  request_ts := clock_timestamp();
  new.created_at := request_ts;
  select s.owner_daily_cap into cap from public.bot_quality_settings s where s.id;
  if cap is null then
    raise exception using errcode = '55000', message = 'bot_quality: settings row missing';
  end if;
  select ts.timezone into zone from public.tenant_settings ts where ts.tenant_id = new.tenant_id;
  zone := coalesce(zone, 'UTC');
  day_start := date_trunc('day', request_ts at time zone zone) at time zone zone;
  select count(*) into used from public.bot_evaluations e
   where e.tenant_id = new.tenant_id
     and e.requested_by_role = 'tenant_owner'
     and e.suite = 'standard'
     and e.created_at >= day_start
     and (e.failure_kind is null or e.failure_kind not in ('infrastructure', 'shutdown'));
  if used >= cap then
    raise exception using errcode = 'BQCAP',
      message = format('bot_quality_daily_cap: %s of %s evaluations used today', used, cap),
      detail = zone, hint = cap::text;
  end if;
  return new;
end;
$$;

-- After insert: the owner's request is audited with the owner's user id (plan section 6). The
-- tenant runtime may only write 'system' audit rows, so this definer trigger writes it.
create or replace function app.bot_evaluations_owner_audit()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
begin
  if new.requested_by_role = 'tenant_owner' then
    insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type, entity_id, metadata)
    values (new.tenant_id, new.created_by, 'user', 'bot.evaluation_requested', 'bot_evaluation',
            new.id::text, jsonb_build_object('version_id', new.config_version_id, 'requested_by_role',
                                             new.requested_by_role, 'partial', false, 'repeats', new.repeats));
  end if;
  return null;
end;
$$;

-- Who requested a run, as whom, and when, never changes afterwards (so quota cannot be freed by
-- relabelling or re-dating a run).
create or replace function app.bot_evaluations_request_immutable()
returns trigger
language plpgsql
set search_path = pg_catalog, public, app, pg_temp
as $$
begin
  if new.requested_by_role is distinct from old.requested_by_role
     or new.created_by is distinct from old.created_by
     or new.created_at is distinct from old.created_at
     or new.tenant_id is distinct from old.tenant_id
     or new.suite is distinct from old.suite then
    raise exception using errcode = '42501', message = 'bot_quality: the request fields of an evaluation are immutable';
  end if;
  return new;
end;
$$;

grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.bot_evaluations_owner_cap() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.bot_evaluations_owner_audit() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke all on function app.bot_evaluations_owner_cap() from public;
revoke all on function app.bot_evaluations_owner_audit() from public;
revoke all on function app.bot_evaluations_request_immutable() from public;

create trigger bot_evaluations_owner_cap before insert on public.bot_evaluations
  for each row execute function app.bot_evaluations_owner_cap();
create trigger bot_evaluations_owner_audit after insert on public.bot_evaluations
  for each row execute function app.bot_evaluations_owner_audit();
create trigger bot_evaluations_request_immutable before update on public.bot_evaluations
  for each row execute function app.bot_evaluations_request_immutable();

-- Change the owner daily cap (platform administrators only). Returns the previous value; a
-- change is audited in the same transaction, setting the current value again writes nothing.
-- It takes effect on the next request (the trigger reads the row every time).
create or replace function app.platform_set_bot_quality_owner_cap(p_cap integer)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  previous integer;
begin
  perform app.require_platform_admin();
  if p_cap is null or p_cap < 0 or p_cap > 50 then
    raise exception using errcode = '22023', message = 'bot_quality_owner_cap: must be between 0 and 50';
  end if;
  select s.owner_daily_cap into previous from public.bot_quality_settings s where s.id for update;
  if previous is null then
    raise exception using errcode = '55000', message = 'bot_quality: settings row missing';
  end if;
  if previous = p_cap then
    return previous;
  end if;
  update public.bot_quality_settings
     set owner_daily_cap = p_cap, updated_by = app.current_user_id(), updated_at = now()
   where id;
  insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type, entity_id, metadata)
  values (null, app.current_user_id(), 'platform', 'bot_quality.owner_cap_changed', 'bot_quality_settings',
          'owner_daily_cap', jsonb_build_object('old_cap', previous, 'new_cap', p_cap));
  return previous;
end;
$$;

grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.platform_set_bot_quality_owner_cap(integer) owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke all on function app.platform_set_bot_quality_owner_cap(integer) from public;
revoke execute on function app.platform_set_bot_quality_owner_cap(integer) from app_backend, authenticated, anon;
grant execute on function app.platform_set_bot_quality_owner_cap(integer) to saas_platform_admin;

-- The current owner daily cap, for the admin page (platform administrators only).
create or replace function app.platform_bot_quality_owner_cap()
returns integer
language plpgsql
stable
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
begin
  perform app.require_platform_admin();
  return (select s.owner_daily_cap from public.bot_quality_settings s where s.id);
end;
$$;

grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.platform_bot_quality_owner_cap() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke all on function app.platform_bot_quality_owner_cap() from public;
revoke execute on function app.platform_bot_quality_owner_cap() from app_backend, authenticated, anon;
grant execute on function app.platform_bot_quality_owner_cap() to saas_platform_admin;
