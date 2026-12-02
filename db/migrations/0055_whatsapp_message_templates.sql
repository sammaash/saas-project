-- ============================================================================
-- 0055 -- WhatsApp message templates, template history, messaging consent,
--         template messages and WABA -> tenant resolution for template webhooks
-- ============================================================================
-- Test environment only. NOT approved for any production apply; that needs the normal
-- owner-authorised apply process.
--
--   whatsapp_templates        a tenant's template for one of ITS channels (WABA), with the
--                             local lifecycle (draft -> validated -> owner_approved ->
--                             submitting -> pending -> approved | rejected | paused ...),
--                             the Meta id, and the status/category Meta last reported.
--   whatsapp_template_events  append-only history (edits, approvals, submissions, Meta
--                             status/category webhooks). Webhook events are de-duplicated.
--   customer_messaging_consents  recorded opt-in / opt-out per customer and category.
--   messages.message_type     gains 'template' (the one change to an existing constraint).
--   app.resolve_tenant_by_waba  the tenant of a WABA id, ONLY when exactly one tenant has it
--                             (0054 makes that the rule for new writes).
--
-- Security model (as 0045/0053/0054): RLS enabled AND forced; app_backend policies keyed on
-- app.current_tenant_id(); no DELETE grants (templates are archived, history is append-only,
-- consent is superseded by a newer row); child rows reference parents by (id, tenant_id).
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Templates
-- ---------------------------------------------------------------------------
create table public.whatsapp_templates (
  id               uuid        not null default gen_random_uuid(),
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  channel_id       uuid        not null,
  name             text        not null,
  language         text        not null default 'en',
  category         text        not null,
  meta_category    text,
  parameter_format text        not null default 'named',
  header_text      text,
  body_text        text        not null,
  footer_text      text,
  variables        jsonb       not null default '[]'::jsonb,
  status           text        not null default 'draft',
  meta_template_id text,
  meta_status      text,
  rejected_reason  text,
  quality_score    text,
  version          integer     not null default 1,
  content_hash     text        not null,
  approved_hash    text,
  approved_by      uuid,
  approved_at      timestamptz,
  submitted_at     timestamptz,
  last_synced_at   timestamptz,
  created_by       uuid,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (id),
  constraint whatsapp_templates_id_tenant_key unique (id, tenant_id),
  constraint whatsapp_templates_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id),
  -- PostgreSQL caps regex repetition counts at 255, so the 512 limit is a length check.
  constraint whatsapp_templates_name_check
    check (name ~ '^[a-z0-9_]+$' and char_length(name) <= 512),
  constraint whatsapp_templates_language_check check (language ~ '^[a-z]{2,3}(_[A-Z]{2})?$'),
  constraint whatsapp_templates_category_check
    check (category in ('UTILITY', 'MARKETING')),
  constraint whatsapp_templates_meta_category_check
    check (meta_category is null or meta_category in ('UTILITY', 'MARKETING', 'AUTHENTICATION')),
  constraint whatsapp_templates_format_check check (parameter_format = 'named'),
  constraint whatsapp_templates_status_check
    check (status in ('draft', 'validated', 'owner_approved', 'submitting', 'submit_unknown',
                      'pending', 'approved', 'rejected', 'paused', 'disabled', 'archived_local')),
  constraint whatsapp_templates_lengths check (
        char_length(body_text) between 1 and 1024
    and (header_text is null or char_length(header_text) between 1 and 60)
    and (footer_text is null or char_length(footer_text) between 1 and 60)),
  constraint whatsapp_templates_variables_array check (jsonb_typeof(variables) = 'array'),
  constraint whatsapp_templates_hash_check check (content_hash ~ '^[0-9a-f]{64}$'
    and (approved_hash is null or approved_hash ~ '^[0-9a-f]{64}$')),
  constraint whatsapp_templates_meta_id_check
    check (meta_template_id is null or meta_template_id ~ '^[0-9]{1,32}$'),
  -- A template is never shown as approved unless Meta reported a sendable status
  -- (APPROVED; FLAGGED = approved with a quality warning; REINSTATED = approved again).
  constraint whatsapp_templates_approved_needs_meta check (
    status <> 'approved' or (meta_template_id is not null
                             and meta_status in ('APPROVED', 'FLAGGED', 'REINSTATED'))),
  constraint whatsapp_templates_owner_approval check (
    status not in ('owner_approved', 'submitting', 'submit_unknown')
    or (approved_by is not null and approved_at is not null and approved_hash is not null))
);
create unique index whatsapp_templates_name_language_idx
  on public.whatsapp_templates (tenant_id, channel_id, name, language)
  where status <> 'archived_local';
create unique index whatsapp_templates_meta_id_idx
  on public.whatsapp_templates (tenant_id, meta_template_id)
  where meta_template_id is not null;
create index whatsapp_templates_tenant_idx on public.whatsapp_templates (tenant_id, updated_at desc);

drop trigger if exists whatsapp_templates_set_updated_at on public.whatsapp_templates;
create trigger whatsapp_templates_set_updated_at
  before update on public.whatsapp_templates
  for each row execute function app.set_updated_at();

-- ---------------------------------------------------------------------------
-- 2. Template history (append-only)
-- ---------------------------------------------------------------------------
create table public.whatsapp_template_events (
  id            bigint generated always as identity primary key,
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  template_id   uuid        not null,
  event         text        not null,
  from_status   text,
  to_status     text,
  detail        jsonb       not null default '{}'::jsonb,
  dedupe_key    text,
  actor_user_id uuid,
  created_at    timestamptz not null default now(),
  constraint whatsapp_template_events_template_fk
    foreign key (template_id, tenant_id) references public.whatsapp_templates (id, tenant_id)
    on delete cascade,
  constraint whatsapp_template_events_event_check
    check (event in ('created', 'edited', 'validated', 'approved', 'submitted', 'submit_unknown',
                     'submit_resolved', 'submit_failed', 'meta_status', 'category_changed',
                     'synced', 'revised', 'archived')),
  constraint whatsapp_template_events_detail_object check (jsonb_typeof(detail) = 'object'),
  constraint whatsapp_template_events_dedupe_check
    check (dedupe_key is null or dedupe_key ~ '^[0-9a-f]{64}$')
);
create unique index whatsapp_template_events_dedupe_idx
  on public.whatsapp_template_events (tenant_id, dedupe_key) where dedupe_key is not null;
create index whatsapp_template_events_template_idx
  on public.whatsapp_template_events (template_id, created_at);

-- ---------------------------------------------------------------------------
-- 3. Messaging consent (latest row per customer + category wins)
-- ---------------------------------------------------------------------------
create table public.customer_messaging_consents (
  id          uuid        not null default gen_random_uuid(),
  tenant_id   uuid        not null references public.tenants (id) on delete cascade,
  customer_id uuid        not null,
  category    text        not null,
  status      text        not null,
  source      text        not null,
  recorded_by uuid,
  recorded_at timestamptz not null default now(),
  primary key (id),
  constraint customer_messaging_consents_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade,
  constraint customer_messaging_consents_category_check
    check (category in ('UTILITY', 'MARKETING')),
  constraint customer_messaging_consents_status_check
    check (status in ('opted_in', 'opted_out')),
  constraint customer_messaging_consents_source_check
    check (char_length(btrim(source)) between 3 and 300)
);
create index customer_messaging_consents_lookup_idx
  on public.customer_messaging_consents (tenant_id, customer_id, category, recorded_at desc);

-- ---------------------------------------------------------------------------
-- 4. RLS + grants for the three tables
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['whatsapp_templates', 'whatsapp_template_events',
                           'customer_messaging_consents']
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
grant select, insert, update on public.whatsapp_templates to app_backend;
-- History and consent are append-only for the application.
grant select, insert on public.whatsapp_template_events to app_backend;
grant select, insert on public.customer_messaging_consents to app_backend;
-- Supabase default privileges grant new sequences to its exposed roles (see 0041).
revoke all on sequence public.whatsapp_template_events_id_seq from public, anon, authenticated;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on sequence public.whatsapp_template_events_id_seq from service_role;
  end if;
end
$$;
grant usage, select on sequence public.whatsapp_template_events_id_seq to app_backend;

-- ---------------------------------------------------------------------------
-- 5. Template messages
-- ---------------------------------------------------------------------------
alter table public.messages drop constraint if exists messages_message_type_check;
alter table public.messages add constraint messages_message_type_check
  check (message_type in ('text', 'image', 'document', 'audio', 'video', 'interactive',
                          'location', 'contacts', 'other', 'template'));

-- ---------------------------------------------------------------------------
-- 6. WABA -> tenant (template webhooks carry the account id, not a phone number id)
-- ---------------------------------------------------------------------------
create or replace function app.resolve_tenant_by_waba(p_waba_id text)
returns uuid
language sql
stable
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
  -- Exactly one tenant, or NULL. Two tenants on one account (possible only for rows
  -- written before 0054's trigger) resolve to NULL, so the event is ignored, never misrouted.
  select case when count(distinct c.tenant_id) = 1 then min(c.tenant_id::text)::uuid end
    from public.tenant_channels c
   where p_waba_id is not null and c.waba_id = p_waba_id;
$$;
comment on function app.resolve_tenant_by_waba(text) is
  'Tenant owning a WABA id, only when exactly one tenant has it; NULL otherwise.';
revoke all on function app.resolve_tenant_by_waba(text) from public;
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.resolve_tenant_by_waba(text) owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
grant execute on function app.resolve_tenant_by_waba(text) to app_backend;
