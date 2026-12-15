-- ============================================================================
-- 0067 -- Message reactions: customer emoji reactions to our messages, kept as feedback (T1035)
-- ============================================================================
-- Not applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT (reactions are ignored, the
-- feedback page says the feature is not switched on yet) and detects the table when it appears.
--
-- WhatsApp has no button a business can put under a message, but a customer can react to any
-- message with an emoji; Meta then sends a webhook message of type "reaction"
-- (reaction.message_id = the wamid reacted to, reaction.emoji empty when the reaction is removed).
--
--   message_reactions   one row per (message, customer): the CURRENT reaction.
--                       * A new reaction REPLACES the old one (same row, emoji and updated_at change).
--                       * Removing a reaction DELETES the row (WhatsApp sends an empty emoji): the
--                         table holds what customers currently feel, not a history of changes.
--                       * Only reactions to OUTBOUND messages sent by the assistant or staff are
--                         stored (enforced by the application, which looks the message up in the
--                         same tenant and channel).
--                       No message text and no phone number is stored here.
--
-- Transaction: like every migration in this folder, this file has no BEGIN/COMMIT of its own. It is
-- applied only through db/build_migration_bundle.py, which wraps it in a single `begin; ... commit;`
-- transaction (lock_timeout set, ledger precondition checked), so it commits completely or changes
-- nothing. Do not run it statement by statement with autocommit.
--
-- Additive only: one new table and its indexes, nothing else. No existing table, policy, grant,
-- function or trigger is changed and no existing row is touched (no backfill).
--
-- Tenant isolation: tenant_id on the row, FORCED row level security, one policy per command for
-- app_backend (tenant_id = app.current_tenant_id()), the same pattern as 0064 and 0066, and composite
-- foreign keys so a reaction can only point at a message, conversation and customer OF ITS OWN tenant.
--
-- Privileges (least needed): app_backend gets select, insert, delete, and update on ONLY the three
-- columns a replacement changes (emoji, reacted_at, updated_at). Nothing for public, anon,
-- authenticated or service_role. No sequence is created (uuid key), so no default privilege leaks.
--
-- ROLLBACK NOTE: the application ignores the table while it is absent, and reads and writes it only
-- through the feedback code paths. To remove it, as a NEW forward migration (never by editing this
-- file):   drop table public.message_reactions;
-- Nothing else depends on it (no function, trigger or view references it). Run the apply package's
-- backup first if the table holds reactions you want to keep.
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.messages') is null
     or pg_catalog.to_regclass('public.conversations') is null
     or pg_catalog.to_regclass('public.customers') is null then
    raise exception using errcode = '55000',
      message = '0067 pre-check: migration 0033 (customers, conversations, messages) must be applied first';
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'app_backend') then
    raise exception using errcode = '55000',
      message = '0067 pre-check: the app_backend role must exist';
  end if;
end
$$;

create table public.message_reactions (
  -- uuid, not an identity column: no sequence means no default privileges leak to the Data API roles.
  id              uuid        primary key default gen_random_uuid(),
  tenant_id       uuid        not null references public.tenants (id) on delete cascade,
  message_id      uuid        not null,
  conversation_id uuid        not null,
  customer_id     uuid        not null,
  emoji           text        not null,
  reacted_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  -- One current reaction per customer per message: a new reaction replaces the old one.
  constraint message_reactions_once unique (message_id, customer_id),
  constraint message_reactions_emoji_check
    check (char_length(emoji) between 1 and 32 and emoji = btrim(emoji)),
  -- A reaction can only point at a message / conversation / customer of the SAME tenant.
  constraint message_reactions_message_fkey
    foreign key (message_id, tenant_id) references public.messages (id, tenant_id) on delete cascade,
  constraint message_reactions_conversation_fkey
    foreign key (conversation_id, tenant_id) references public.conversations (id, tenant_id) on delete cascade,
  constraint message_reactions_customer_fkey
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id) on delete cascade
);

create index message_reactions_conversation_idx
  on public.message_reactions (tenant_id, conversation_id, updated_at);
create index message_reactions_period_idx
  on public.message_reactions (tenant_id, reacted_at);

comment on table public.message_reactions is
  'Current customer emoji reaction per (message, customer), to assistant/staff messages only (0067). '
  'A new reaction replaces the old one; removing a reaction deletes the row. No message text, no phone number.';

alter table public.message_reactions enable row level security;
alter table public.message_reactions force row level security;
create policy message_reactions_backend_select on public.message_reactions
  for select to app_backend using (tenant_id = app.current_tenant_id());
create policy message_reactions_backend_insert on public.message_reactions
  for insert to app_backend with check (tenant_id = app.current_tenant_id());
create policy message_reactions_backend_update on public.message_reactions
  for update to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
create policy message_reactions_backend_delete on public.message_reactions
  for delete to app_backend using (tenant_id = app.current_tenant_id());

revoke all on public.message_reactions from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.message_reactions from service_role;
  end if;
end
$$;
grant select, insert, delete on public.message_reactions to app_backend;
grant update (emoji, reacted_at, updated_at) on public.message_reactions to app_backend;
