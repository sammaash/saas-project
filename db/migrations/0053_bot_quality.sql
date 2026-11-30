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
-- Additive only: no existing table, column, policy or grant changes.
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
  constraint bot_evaluations_summary_size check (octet_length(summary::text) <= 262144)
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
  primary key (id),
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
