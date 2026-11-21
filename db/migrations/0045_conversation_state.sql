-- ============================================================================
-- 0045 -- authoritative conversation state (Phase 1, R1 / S3)
-- ============================================================================
-- One state document per conversation: the server-owned record of the customer's open
-- request (items, sizes, quantities, pending question, workflow). The application reads
-- and writes it as a whole under a revision counter; the model never writes it directly.
--
-- Security model (as 0037 / 0044):
--   * tenant-scoped rows; RLS enabled AND forced; policies for app_backend only, keyed on
--     app.current_tenant_id();
--   * app_backend may SELECT, INSERT and UPDATE -- no DELETE grant. Rows disappear only
--     through the ON DELETE CASCADE of the owning conversation or tenant (referential
--     actions run as the table owner, not as an application role);
--   * no grant to anon / authenticated / service_role (the Data API cannot reach it), and
--     no grant to saas_platform_admin (post-0030 rule, decision DP-8): platform staff see
--     the request through the handover details, never this table.
--
-- Handover reasons: quotation_request and delivery_charge are added to the allowed set.
-- Existing rows already satisfy the wider check.
--
-- Additive only. Deploy order: migration first, then code (REQUIRED_SCHEMA names the
-- table). Not touched: quotations, quotation_documents, quotation_briefs, products,
-- product_variants. No back-fill.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- Conversation state
-- ---------------------------------------------------------------------------
create table public.conversation_state (
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  conversation_id  uuid        not null,
  state            jsonb       not null default '{}'::jsonb,
  revision         integer     not null default 0,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (tenant_id, conversation_id),
  constraint conversation_state_conversation_fk
    foreign key (conversation_id, tenant_id)
    references public.conversations (id, tenant_id) on delete cascade,
  constraint conversation_state_state_object
    check (jsonb_typeof(state) = 'object'),
  constraint conversation_state_state_size
    check (octet_length(state::text) <= 65536),
  constraint conversation_state_revision_check
    check (revision >= 0)
);

comment on table public.conversation_state is
  'Server-owned state of one conversation (open request, pending question, workflow). '
  'One row per conversation; never shared between tenants or conversations.';
comment on column public.conversation_state.revision is
  'Incremented on every write; writers compare it to detect a concurrent update.';

-- Staleness sweep, always tenant-scoped.
create index conversation_state_tenant_updated_idx
  on public.conversation_state (tenant_id, updated_at);

drop trigger if exists conversation_state_set_updated_at on public.conversation_state;
create trigger conversation_state_set_updated_at
  before update on public.conversation_state
  for each row execute function app.set_updated_at();

-- ---------------------------------------------------------------------------
-- Row Level Security: tenant-scoped, backend only (same predicate as 0037).
-- ---------------------------------------------------------------------------
alter table public.conversation_state enable row level security;
alter table public.conversation_state force row level security;

drop policy if exists conversation_state_backend_select on public.conversation_state;
create policy conversation_state_backend_select on public.conversation_state
  for select to app_backend
  using (tenant_id = app.current_tenant_id());

drop policy if exists conversation_state_backend_all on public.conversation_state;
create policy conversation_state_backend_all on public.conversation_state
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());

-- ---------------------------------------------------------------------------
-- Grants: app_backend SELECT, INSERT, UPDATE only. Revoke Supabase default grants.
-- ---------------------------------------------------------------------------
revoke all on public.conversation_state from public, anon, authenticated;
grant select, insert, update on public.conversation_state to app_backend;

do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    execute 'revoke all on public.conversation_state from service_role';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- Handover reasons: add quotation_request and delivery_charge.
-- ---------------------------------------------------------------------------
alter table public.handover_requests
  drop constraint handover_requests_reason_check;

alter table public.handover_requests
  add constraint handover_requests_reason_check
  check (reason in ('unlisted_product', 'unavailable_variant', 'custom_order',
                    'customer_request', 'quotation_request', 'delivery_charge'))
  not valid;

alter table public.handover_requests
  validate constraint handover_requests_reason_check;
